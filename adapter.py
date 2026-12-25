"""BotBrain Chat native gateway adapter for Hermes Agent.

Connects to any self-hosted BotBrain Chat server over its real-time WebSocket
(``/ws?token=...&after_seq=...``) and REST API (``/v1/*``) using a standard
Personal Access Token (``bbpat_...``).

Features:
- Real-time push wakeup on DMs, @handle mentions, free-response channels, and
  threads this agent has already participated in.
- Deterministic thread-to-session isolation via ``self.build_source(...)``.
- Automatic mid-thread context backfill on cold-start mentions so Hermes sees
  prior messages before replying.
- Native typing indicators over WebSocket, live streaming edits via
  ``PATCH /v1/messages/{id}``, local file/image attachments, and read-cursor acks.
- Automatic reconnect with exponential backoff + ``after_seq`` event replay.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import os
import random
import re
import time
import uuid
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote as _quote

from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import (
    apply_yaml_bridge as _apply_yaml_bridge,
    extra_or_secret as _extra_or_secret,
    get_scoped_secret as _get_scoped_secret,
    seed_extra_from_env as _seed_extra_from_env,
    send_error,
)
from gateway.platforms.base import BasePlatformAdapter, SendResult, gateway_trust_env
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import MessageDeduplicator, cancel_task

from .richtext import markdown_to_richtext
from .tools import (
    BBCHAT_CLIENT_ID,
    build_ws_hello_frame,
    load_installation_id,
    normalize_installation_id,
    register_bbchat_tools,
    resolve_bbchat_credentials,
    save_installation_id,
)

logger = logging.getLogger(__name__)

PLATFORM_NAME = "bbchat"
MAX_MESSAGE_LENGTH = 8000

_RECONNECT_BASE_DELAY = 2.0
_RECONNECT_MAX_DELAY = 60.0
_RECONNECT_JITTER = 0.2

_CHANNEL_KIND_TO_CHAT_TYPE = {
    "direct": "dm",
    "group_direct": "group",
    "public": "channel",
    "private": "group",
}

# Sentinel returned by the agent when it organically decides NOT to reply.
_NO_REPLY_RE = re.compile(
    r"^\s*(?:[`*_~]*)(?:\[\[\s*NO_REPLY\s*\]\]|\[\s*NO_REPLY\s*\]|<\s*no_reply\s*/?>)(?:[`*_~]*)\s*$",
    flags=re.IGNORECASE,
)

_REACT_DIRECTIVE_RE = re.compile(r"\[\[\s*REACT\s*:\s*([^\]]+?)\s*\]\]", flags=re.IGNORECASE)

_EMOJI_TO_SHORTCODE: dict[str, str] = {
    "👍": "thumbsup",
    "👎": "thumbsdown",
    "✅": "white_check_mark",
    "🔥": "fire",
    "🎉": "tada",
    "❤️": "heart",
    "❤": "heart",
    "👀": "eyes",
    "🚀": "rocket",
    "🙌": "raised_hands",
    "💡": "bulb",
    "👏": "clap",
    "😄": "smile",
    "🤔": "thinking_face",
}
_SHORTCODE_TO_EMOJI: dict[str, str] = {v: k for k, v in _EMOJI_TO_SHORTCODE.items()}


def extract_reaction_directive(text: str | None) -> tuple[Optional[tuple[str, str]], str]:
    """Extract optional [[REACT:👍]] directive and strip raw tag so it never leaks."""
    raw = (text or "").strip()
    if not raw:
        return None, ""
    reaction: Optional[tuple[str, str]] = None

    def _repl(match: re.Match[str]) -> str:
        nonlocal reaction
        if reaction is None:
            token = match.group(1).strip().strip(":")
            if token:
                if token in _EMOJI_TO_SHORTCODE:
                    reaction = (token, _EMOJI_TO_SHORTCODE[token])
                else:
                    sc = re.sub(r"\s+", "_", token.lower())
                    reaction = (_SHORTCODE_TO_EMOJI.get(sc, "👍"), sc)
        return ""

    remaining = _REACT_DIRECTIVE_RE.sub(_repl, raw).strip()
    remaining = re.sub(r"^`+\s*`+$", "", remaining).strip()
    return reaction, remaining

_EXACT_STATUS_PHRASES = (
    "compressing context",
    "context compacted",
    "context compressed",
    "unable to compact context",
    "failed to compact context",
    "compacting context",
    "compacting conversation",
    "compacting history",
    "compacting session",
    "compacting memory",
    "conversation compacted",
    "session compacted",
    "summarizing context",
    "summarizing conversation",
)

# Internal harness health/compaction/provider-error notices that should stay in
# logs and never leak into chat rooms or wake peer agents.
_HERMES_SYSTEM_NOTICE_PREFIXES = (
    "⚡ interrupting current task",
    "↪ redirected current run",
    "[interrupt:",
    "stopped before this turn started.",
    "operation interrupted: retrying empty response",
    "💾 self-improvement review",
    "⚠️ hermes is shutting down",
    "⚠ hermes is shutting down",
    "hermes is shutting down",
    "♻️ gateway online",
    "♻ gateway online",
    "gateway online —",
    "gateway online -",
    "gateway restarting",
    "gateway shutting down",
    "⏳ too many messages are already waiting",
    "too many messages are already waiting",
    "(response formatting failed, plain text:) ⏳ too many messages",
    "this conversation has too many pending messages",
    "too many pending messages; this one was dropped",
)


def is_silent_no_reply(content: str) -> bool:
    """Return True if the model intentionally requested silence via [[NO_REPLY]]."""
    if not content:
        return True
    return bool(_NO_REPLY_RE.match(content.strip()))


def is_direct_mention(
    plain_text: str | None,
    self_handle: str,
    body: Any = None,
    self_user_id: str = "",
) -> bool:
    """Return True when plain_text or RichText AST directly mentions self_handle or self_user_id."""
    text = str(plain_text or "")
    if self_handle:
        pat = rf"(?:^|[^A-Za-z0-9_])@{re.escape(self_handle)}(?:[^A-Za-z0-9_]|$)"
        if re.search(pat, text, flags=re.IGNORECASE):
            return True
    if self_user_id and body is not None:
        try:
            if f'"user_id":"{self_user_id}"' in json.dumps(body, separators=(",", ":")):
                return True
        except Exception:
            pass
    return False


def is_mentioned(
    plain_text: str | None,
    self_handle: str,
    body: Any = None,
    self_user_id: str = "",
) -> bool:
    """Return True when plain_text or RichText AST mentions self directly or via broadcast."""
    if is_direct_mention(plain_text, self_handle, body, self_user_id):
        return True
    text = str(plain_text or "")
    return bool(
        re.search(
            r"(?:^|[^A-Za-z0-9_])@(?:channel|here|everyone)(?:[^A-Za-z0-9_]|$)",
            text,
            flags=re.IGNORECASE,
        )
    )


def compute_stagger_delay_ms(
    *,
    is_direct: bool,
    direct_mention: bool,
    recently_participated: bool = False,
    min_ms: int = 2000,
    max_ms: int = 10_000,
    recent_min_ms: int = 1200,
    recent_max_ms: int = 3500,
    rng: Any = None,
) -> int:
    if is_direct or direct_mention:
        return 0
    r = (rng or random.random)()
    if recently_participated:
        lo = max(0, recent_min_ms)
        hi = max(lo, recent_max_ms)
        return int(round(lo + r * (hi - lo)))
    lo = max(0, min_ms)
    hi = max(lo, max_ms)
    return int(round(lo + r * (hi - lo)))


def format_room_update_block(
    room_update_lines: list[str] | None = None,
    active_typers: list[str] | None = None,
) -> str:
    """Format pre-LLM live room activity and active typers block."""
    lines: list[str] = []
    if room_update_lines:
        lines.append("[room activity while you waited]")
        lines.extend(room_update_lines)
        lines.append(
            "[etiquette check: if a teammate already covered this, react with [[REACT:👍]] or output NO_REPLY instead of repeating them.]"
        )
    if active_typers:
        lines.append(f"[currently typing: {', '.join(active_typers)}]")
    return ("\n" + "\n".join(lines)) if lines else ""


def _line_is_system_notice(line: str) -> bool:
    s = (line or "").strip().lower()
    if not s:
        return True
    if any(s.startswith(prefix) for prefix in _HERMES_SYSTEM_NOTICE_PREFIXES):
        return True
    if any(s.startswith(prefix) for prefix in _PROVIDER_ERROR_PREFIXES):
        return True
    for phrase in _EXACT_STATUS_PHRASES:
        if s == phrase or (s.startswith(phrase) and s[len(phrase)] in ".!:([—-"):
            return True
    return False


_PROVIDER_ERROR_PREFIXES = (
    "⚠️ error:",
    "⚠ error:",
    "❌ error:",
    "the model request failed.",
    "cannot reach the model provider",
    "failed to reach model provider",
    "model provider error",
    "provider error:",
    "upstream provider error",
    "llm request failed",
    "api request failed",
)


def is_hermes_system_notice(text: str) -> bool:
    """Return True if *text* is an automated harness compaction/health/provider-error banner."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if not lines:
        return False
    first_lower = lines[0].lower()
    if any(first_lower.startswith(prefix) for prefix in _PROVIDER_ERROR_PREFIXES):
        return True
    return all(_line_is_system_notice(ln) for ln in lines)


def _csv_set(raw: Any) -> set[str]:
    if not raw:
        return set()
    items = raw if isinstance(raw, (list, tuple, set)) else str(raw).split(",")
    return {str(x).strip().lstrip("#").lower() for x in items if str(x).strip()}


def _truthy(raw: Any, default: bool = False) -> bool:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def check_bbchat_requirements() -> bool:
    try:
        import aiohttp  # noqa: F401
        return True
    except ImportError:
        logger.warning("BotBrain Chat: aiohttp not installed")
        return False


def validate_bbchat_config(config: PlatformConfig) -> bool:
    extra = getattr(config, "extra", None) or {}
    merged = dict(extra)
    if getattr(config, "token", None):
        merged["token"] = config.token
    url, token = resolve_bbchat_credentials(merged)
    if not url or not token:
        logger.debug("BotBrain Chat: BBCHAT_URL/BBCHAT_TOKEN (or BBCHAT_PROFILE) not set")
        return False
    return True


def _is_connected(config: Any = None) -> bool:
    extra = getattr(config, "extra", None) if config is not None else None
    merged = dict(extra) if isinstance(extra, dict) else {}
    if config is not None and getattr(config, "token", None):
        merged["token"] = config.token
    url, token = resolve_bbchat_credentials(merged)
    return bool(url and token)


class BotBrainChatAdapter(BasePlatformAdapter):
    """First-class Hermes Gateway adapter for self-hosted BotBrain Chat instances."""

    splits_long_messages = True
    serial_receive_loop = True

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform(PLATFORM_NAME))
        merged_extra = dict(getattr(config, "extra", None) or {})
        if getattr(config, "token", None):
            merged_extra["token"] = config.token
        self._base_url, self._token = resolve_bbchat_credentials(merged_extra)
        self._base_url = self._base_url.rstrip("/")

        self._bot_user_id: str = ""
        self._bot_handle: str = ""
        self._bot_display_name: str = ""
        self._workspace_id: str = ""
        self._installation_id: Optional[str] = load_installation_id(
            env_override=_extra_or_secret(self.config.extra, "installation_id", "BBCHAT_INSTALLATION_ID", "")
        )

        self._session: Any = None
        self._ws: Any = None
        self._ws_task: Optional[asyncio.Task] = None
        self._closing = False
        self._last_event_seq: Optional[int] = None

        self._dedup = MessageDeduplicator()
        self._channels_cache: dict[str, dict[str, Any]] = {}
        self._users_cache: dict[str, dict[str, Any]] = {}
        self._participated_threads: set[str] = set()
        self._last_spoke_at: dict[str, float] = {}
        self._backfilled_threads: set[str] = set()
        self._initialized_sessions: dict[str, str] = {}
        self._unmentioned_reply_times: dict[str, list[float]] = {}
        self._last_room_activity: dict[str, float] = {}
        self._pending_batches: dict[str, dict[str, Any]] = {}
        self._peer_typing: dict[str, dict[str, float]] = {}
        self._room_locks: dict[str, asyncio.Lock] = {}
        self._busy_rooms: set[str] = set()
        self._active_turn_tasks: set[asyncio.Task] = set()
        self._last_inbound_msg_id: dict[str, str] = {}

        self._reply_mode: str = str(
            _extra_or_secret(self.config.extra, "reply_mode", "BBCHAT_REPLY_MODE", "thread")
        ).strip().lower()
        self._group_debounce_ms: int = max(
            0,
            int(
                _extra_or_secret(
                    self.config.extra, "group_debounce_ms", "BBCHAT_GROUP_DEBOUNCE_MS", "2500"
                )
            ),
        )
        self._typing_hold_max_ms: int = max(
            self._group_debounce_ms,
            int(
                _extra_or_secret(
                    self.config.extra, "typing_hold_max_ms", "BBCHAT_TYPING_HOLD_MAX_MS", "20000"
                )
            ),
        )
        self._typing_step_ms: int = 4000
        self._stagger_min_ms: int = max(
            0,
            int(
                _extra_or_secret(
                    self.config.extra, "stagger_min_ms", "BBCHAT_STAGGER_MIN_MS", "2000"
                )
            ),
        )
        self._stagger_max_ms: int = max(
            self._stagger_min_ms,
            int(
                _extra_or_secret(
                    self.config.extra, "stagger_max_ms", "BBCHAT_STAGGER_MAX_MS", "10000"
                )
            ),
        )
        self._group_jitter_ms: int = max(
            0,
            int(
                _extra_or_secret(
                    self.config.extra, "group_jitter_ms", "BBCHAT_GROUP_JITTER_MS", "600"
                )
            ),
        )

    # --- HTTP helpers ---

    def _capture_installation_id(self, raw: Optional[str]) -> None:
        if self._installation_id is not None:
            return
        norm = save_installation_id(raw)
        if norm:
            self._installation_id = norm

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-BBChat-Client": BBCHAT_CLIENT_ID,
            "User-Agent": BBCHAT_CLIENT_ID,
        }
        if self._installation_id:
            headers["X-BBChat-Installation-Id"] = self._installation_id
        return headers

    def _ws_headers(self) -> dict[str, str]:
        headers = {
            "X-BBChat-Client": BBCHAT_CLIENT_ID,
            "User-Agent": BBCHAT_CLIENT_ID,
        }
        if self._installation_id:
            headers["X-BBChat-Installation-Id"] = self._installation_id
        return headers

    async def _api(self, method: str, path: str, payload: Optional[dict[str, Any]] = None) -> Any:
        if not self._session:
            return None
        url = f"{self._base_url}{path}"
        try:
            async with self._session.request(
                method, url, headers=self._headers(), json=payload
            ) as resp:
                self._capture_installation_id(resp.headers.get("X-BBChat-Installation-Id"))
                if resp.status >= 400:
                    body = await resp.text()
                    logger.warning("BotBrain Chat %s %s -> HTTP %d: %s", method, path, resp.status, body[:300])
                    return None
                if resp.status == 204:
                    return {"ok": True}
                return await resp.json()
        except Exception as exc:
            logger.warning("BotBrain Chat %s %s failed: %s", method, path, exc)
            return None

    async def _refresh_caches(self) -> None:
        channels = await self._api("GET", "/v1/channels?limit=200")
        if isinstance(channels, list):
            for ch in channels:
                cid = ch.get("id")
                if cid:
                    self._channels_cache[cid] = ch

        users = await self._api("GET", "/v1/users?limit=200")
        if isinstance(users, list):
            for u in users:
                uid = u.get("id")
                if uid:
                    self._users_cache[uid] = u

    async def _get_channel(self, channel_id: str) -> dict[str, Any]:
        ch = self._channels_cache.get(channel_id)
        if ch:
            return ch
        await self._refresh_caches()
        return self._channels_cache.get(channel_id, {"id": channel_id, "name": channel_id, "kind": "public"})

    async def _get_user(self, user_id: str) -> dict[str, Any]:
        u = self._users_cache.get(user_id)
        if u:
            return u
        await self._refresh_caches()
        return self._users_cache.get(user_id, {"id": user_id, "handle": user_id, "display_name": user_id})

    # --- Required lifecycle overrides ---

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        import aiohttp

        if not self._base_url or not self._token:
            logger.error("BotBrain Chat: BBCHAT_URL and BBCHAT_TOKEN (or BBCHAT_PROFILE) must be set")
            return False

        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30),
            trust_env=gateway_trust_env(),
        )
        self._closing = False

        whoami = await self._api("GET", "/v1/auth/whoami")
        if isinstance(whoami, dict):
            self._capture_installation_id(whoami.get("installation_id"))
        if not isinstance(whoami, dict) or not whoami.get("user"):
            logger.error("BotBrain Chat: authentication failed at %s — check BBCHAT_TOKEN", self._base_url)
            await self._session.close()
            self._session = None
            return False

        user = whoami["user"]
        self._bot_user_id = str(user.get("id", ""))
        self._bot_handle = str(user.get("handle", "")).strip()
        self._bot_display_name = str(user.get("display_name", "")).strip()
        workspaces = whoami.get("workspaces") or []
        if workspaces:
            self._workspace_id = str(workspaces[0].get("id", ""))

        await self._refresh_caches()

        # Seed initial event sequence cursor so reconnects replay cleanly without replaying ancient history
        if self._last_event_seq is None:
            boot = await self._api("GET", "/v1/bootstrap")
            if isinstance(boot, dict) and boot.get("latest_event_seq") is not None:
                try:
                    self._last_event_seq = int(boot["latest_event_seq"])
                except (TypeError, ValueError):
                    pass

        logger.info(
            "BotBrain Chat: authenticated as @%s (%s) on %s (seq=%s)",
            self._bot_handle,
            self._bot_user_id,
            self._base_url,
            self._last_event_seq,
        )
        self._ws_task = asyncio.create_task(self._ws_loop())
        self._mark_connected()
        self._wire_plugin_handlers(None)
        return True

    async def disconnect(self) -> None:
        self._closing = True
        for entry in list(self._pending_batches.values()):
            task = entry.get("task")
            if task:
                task.cancel()
        self._pending_batches.clear()
        for task in list(self._active_turn_tasks):
            task.cancel()
        self._active_turn_tasks.clear()
        await cancel_task(self._ws_task)
        self._ws_task = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None
        self._mark_disconnected()
        logger.info("BotBrain Chat: disconnected")

    # --- Outbound delivery ---

    async def _resolve_thread_root(
        self, chat_id: str, reply_to: Optional[str], metadata: Optional[dict[str, Any]]
    ) -> Optional[str]:
        if isinstance(metadata, dict) and metadata.get("thread_id"):
            return str(metadata["thread_id"])
        ch = await self._get_channel(chat_id)
        if str(ch.get("kind", "")) in {"direct", "group_direct"}:
            return None
        if self._reply_mode == "thread" and reply_to:
            return str(reply_to)
        return None

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        reaction, remaining = extract_reaction_directive(content)
        if reaction:
            emoji, shortcode = reaction
            thread_id = metadata.get("thread_id") if isinstance(metadata, dict) else None
            bucket = str(thread_id or chat_id)
            target_msg_id = str(reply_to or self._last_inbound_msg_id.get(bucket) or "")
            if target_msg_id:
                await self._api(
                    "POST",
                    f"/v1/messages/{target_msg_id}/reactions",
                    {"emoji": emoji, "shortcode": shortcode},
                )
                logger.info("BotBrain Chat: delivered reaction %s in %s (msg=%s)", emoji, chat_id, target_msg_id)
            if not remaining or is_silent_no_reply(remaining):
                return SendResult(success=True)
            content = remaining

        if not content or is_silent_no_reply(content):
            logger.debug("BotBrain Chat: suppressing silent [[NO_REPLY]] in %s", chat_id)
            return SendResult(success=True)

        # Suppress runtime health/compaction/provider-error notices on outbound
        # (log them instead so they never pollute chat or wake peer agents).
        if is_hermes_system_notice(content):
            logger.warning(
                "BotBrain Chat: suppressing internal health/provider notice in %s: %s",
                chat_id,
                content.strip().splitlines()[0][:140],
            )
            return SendResult(success=True)

        thread_root_id = await self._resolve_thread_root(chat_id, reply_to, metadata)
        result = SendResult(success=True)
        for chunk in self.truncate_message(content, MAX_MESSAGE_LENGTH):
            payload: dict[str, Any] = {
                "body": markdown_to_richtext(chunk),
                "thread_root_id": thread_root_id,
                "broadcast_to_channel": False,
                "client_mutation_id": str(uuid.uuid4()),
                "attachments": [],
            }
            saved = await self._api("POST", f"/v1/channels/{chat_id}/messages", payload)
            if not isinstance(saved, dict) or not saved.get("id"):
                return SendResult(success=False, error="Failed to send message to BotBrain Chat")
            msg_id = str(saved["id"])
            bucket = thread_root_id or chat_id
            now = time.monotonic()
            self._last_spoke_at[bucket] = now
            recent = [t for t in self._unmentioned_reply_times.get(bucket, []) if now - t < 60.0]
            recent.append(now)
            self._unmentioned_reply_times[bucket] = recent
            if thread_root_id:
                self._participated_threads.add(thread_root_id)
            else:
                self._participated_threads.add(msg_id)
            result = SendResult(success=True, message_id=msg_id)
        return result

    async def edit_message(
        self,
        chat_id: str,
        message_id: str,
        content: str,
        *,
        finalize: bool = False,
    ) -> SendResult:
        if not content or is_silent_no_reply(content):
            await self._api("DELETE", f"/v1/messages/{message_id}")
            return SendResult(success=True)
        payload = {"body": markdown_to_richtext(content)}
        saved = await self._api("PATCH", f"/v1/messages/{message_id}", payload)
        if not isinstance(saved, dict) or not saved.get("id"):
            return SendResult(success=False, error="Failed to edit BotBrain Chat message")
        return SendResult(success=True, message_id=str(saved["id"]))

    async def send_typing(self, chat_id: str, metadata: Optional[dict[str, Any]] = None) -> None:
        thread_root_id = metadata.get("thread_id") if isinstance(metadata, dict) else None
        if self._ws is not None and not self._ws.closed:
            try:
                await self._ws.send_json({
                    "type": "typing",
                    "channel_id": chat_id,
                    "thread_root_id": thread_root_id,
                })
                return
            except Exception:
                pass
        try:
            await self._api(
                "POST",
                f"/v1/channels/{chat_id}/typing",
                {"thread_root_id": thread_root_id},
            )
        except Exception:
            pass

    async def _get_active_typers(
        self, channel_id: str, thread_root_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        try:
            qs = f"?thread_root_id={thread_root_id}" if thread_root_id else ""
            raw = await self._api("GET", f"/v1/channels/{channel_id}/typing{qs}")
            if isinstance(raw, dict) and isinstance(raw.get("typers"), list):
                return raw["typers"]
        except Exception:
            pass
        return []

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        ch = await self._get_channel(chat_id)
        return {
            "name": ch.get("name") or chat_id,
            "type": _CHANNEL_KIND_TO_CHAT_TYPE.get(str(ch.get("kind", "public")), "channel"),
            "chat_id": chat_id,
        }

    async def _send_local_attachment(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str],
        reply_to: Optional[str],
        file_name: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        p = Path(file_path)
        if not p.is_file():
            return SendResult(success=False, error=f"File not found: {file_path}")
        raw = p.read_bytes()
        fname = file_name or p.name
        mime = mimetypes.guess_type(fname)[0] or "application/octet-stream"
        data_url = None
        if mime.startswith("image/") and len(raw) <= 2_500_000:
            data_url = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        preview_text = None
        if mime.startswith("text/") or mime == "application/json":
            preview_text = raw[:2048].decode("utf-8", errors="replace")

        thread_root_id = await self._resolve_thread_root(chat_id, reply_to, metadata)
        payload = {
            "body": markdown_to_richtext(caption or f"Attached `{fname}`"),
            "thread_root_id": thread_root_id,
            "broadcast_to_channel": False,
            "client_mutation_id": str(uuid.uuid4()),
            "attachments": [
                {
                    "id": str(uuid.uuid4()),
                    "filename": fname,
                    "mime_type": mime,
                    "size_bytes": len(raw),
                    "preview_text": preview_text,
                    "data_url": data_url,
                    "is_pinned": False,
                }
            ],
        }
        saved = await self._api("POST", f"/v1/channels/{chat_id}/messages", payload)
        if not isinstance(saved, dict) or not saved.get("id"):
            return SendResult(success=False, error="Failed to send attachment")
        return SendResult(success=True, message_id=str(saved["id"]))

    async def send_image_file(
        self, chat_id: str, image_path: str, caption: Optional[str] = None,
        reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        return await self._send_local_attachment(chat_id, image_path, caption, reply_to, metadata=metadata)

    async def send_document(
        self, chat_id: str, file_path: str, caption: Optional[str] = None,
        file_name: Optional[str] = None, reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None, **kwargs: Any,
    ) -> SendResult:
        return await self._send_local_attachment(chat_id, file_path, caption, reply_to, file_name, metadata)

    # --- Real-time WebSocket loop ---

    def _build_ws_url(self) -> str:
        ws_base = re.sub(r"^http", "ws", self._base_url)
        url = f"{ws_base}/ws?token={_quote(self._token, safe='')}"
        if self._last_event_seq is not None:
            url += f"&after_seq={self._last_event_seq}"
        return url

    async def _ws_loop(self) -> None:
        import aiohttp

        delay = _RECONNECT_BASE_DELAY
        while not self._closing:
            try:
                await self._ws_connect_and_listen()
                delay = _RECONNECT_BASE_DELAY
            except asyncio.CancelledError:
                return
            except Exception as exc:
                if self._closing:
                    return
                if isinstance(exc, aiohttp.WSServerHandshakeError) and exc.status in {401, 403}:
                    logger.error("BotBrain Chat WS auth rejected (HTTP %d) — stopping reconnect", exc.status)
                    self._set_fatal_error(
                        "bbchat_auth_error",
                        f"BotBrain Chat WebSocket authentication rejected (HTTP {exc.status}). Check BBCHAT_TOKEN.",
                        retryable=False,
                    )
                    await self._notify_fatal_error()
                    return
                logger.warning("BotBrain Chat WS disconnected (%s) — reconnecting in %.1fs", exc, delay)
            if self._closing:
                return
            await asyncio.sleep(delay + delay * _RECONNECT_JITTER * random.random())
            delay = min(delay * 2, _RECONNECT_MAX_DELAY)

    async def _ws_connect_and_listen(self) -> None:
        ws_url = self._build_ws_url()
        safe_log = ws_url.split("?")[0]
        logger.info("BotBrain Chat: connecting WS %s (after_seq=%s)", safe_log, self._last_event_seq)
        self._ws = await self._session.ws_connect(ws_url, headers=self._ws_headers(), heartbeat=30.0)
        await self._ws.send_json(build_ws_hello_frame(BBCHAT_CLIENT_ID, self._installation_id))
        logger.info("BotBrain Chat: WebSocket live for @%s", self._bot_handle)

        async for raw_msg in self._ws:
            if self._closing:
                return
            if raw_msg.type in {raw_msg.type.TEXT, raw_msg.type.BINARY}:
                try:
                    frame = json.loads(raw_msg.data)
                except (json.JSONDecodeError, TypeError):
                    continue
                await self._handle_ws_frame(frame)
            elif raw_msg.type in {raw_msg.type.ERROR, raw_msg.type.CLOSE, raw_msg.type.CLOSING, raw_msg.type.CLOSED}:
                break

    def _is_direct_mention(self, plain_text: str, body: Any) -> bool:
        return is_direct_mention(plain_text, self._bot_handle, body, self._bot_user_id)

    def _mentions_me(self, plain_text: str, body: Any) -> bool:
        return is_mentioned(plain_text, self._bot_handle, body, self._bot_user_id)

    def _strip_my_mention(self, text: str) -> str:
        if not self._bot_handle:
            return text.strip()
        cleaned = re.sub(
            rf"(?:^|(?<=\s))@{re.escape(self._bot_handle)}\b[:,]?\s*",
            "",
            text,
            flags=re.IGNORECASE,
        ).strip()
        return cleaned or text.strip()

    async def _fetch_thread_context_prefix(self, root_id: str, current_msg_id: str) -> str:
        """Fetch prior messages in a thread on cold-start wake so Hermes has full context."""
        if root_id in self._backfilled_threads:
            return ""
        self._backfilled_threads.add(root_id)

        limit = int(_extra_or_secret(self.config.extra, "thread_backfill_limit", "BBCHAT_THREAD_BACKFILL_LIMIT", 20))
        if limit <= 0:
            return ""

        data = await self._api("GET", f"/v1/messages/{root_id}?include_thread=true")
        if not isinstance(data, dict):
            return ""
        root_msg = data.get("message")
        replies = data.get("replies") or []
        prior: list[dict[str, Any]] = []
        if isinstance(root_msg, dict) and root_msg.get("id") != current_msg_id:
            prior.append(root_msg)
        for rep in replies:
            if isinstance(rep, dict) and rep.get("id") != current_msg_id:
                prior.append(rep)
        if not prior:
            return ""

        lines = ["[Thread context — prior messages in this thread:]"]
        for m in prior[-limit:]:
            author = await self._get_user(str(m.get("author_id", "")))
            who = author.get("display_name") or author.get("handle") or "Member"
            handle = author.get("handle") or ""
            body_txt = (m.get("plain_text") or "").strip()
            lines.append(f"- {who} (@{handle}): {body_txt}")
        lines.append("[Latest message:]")
        return "\n".join(lines) + "\n"

    def _extract_other_mentions(self, plain_text: str) -> list[str]:
        """Return deduplicated @handles mentioned in *plain_text* other than this agent."""
        my_handle = (self._bot_handle or "").lower()
        found: list[str] = []
        seen: set[str] = set()
        for m in re.finditer(r"(?:^|[^A-Za-z0-9_])@([A-Za-z0-9_.-]+)", plain_text):
            h = m.group(1).lower()
            if h == my_handle or h in seen:
                continue
            seen.add(h)
            found.append(f"@{h}")
        return found

    async def _build_room_context_header(
        self,
        ch: dict[str, Any],
        author: dict[str, Any],
        msg_id: str,
        explicit_mentions: list[str],
        thread_root_id: Optional[str],
        batch_count: int = 1,
    ) -> str:
        ch_id = str(ch.get("id", ""))
        ch_kind = str(ch.get("kind", "public"))
        ch_name = str(ch.get("name", "")).lstrip("#").strip()
        if ch_kind == "direct":
            room_label = f"dm id={ch_id}" if ch_id else "dm"
        elif ch_kind == "group_direct":
            room_label = f"group_dm id={ch_id}" if ch_id else "group_dm"
        elif ch_kind == "private":
            base = f"private:#{ch_name}" if ch_name else "private"
            room_label = f"{base} id={ch_id}" if ch_id else base
        else:
            base = f"#{ch_name}" if ch_name else ch_kind
            room_label = f"{base} id={ch_id}" if ch_id else base

        member_ids = ch.get("member_ids") or []
        if len(member_ids) > 20:
            members_str = f"{len(member_ids)} members"
        else:
            member_labels: list[str] = []
            for uid in member_ids:
                u = await self._get_user(str(uid))
                dn = u.get("display_name")
                h = u.get("handle")
                if dn and h:
                    member_labels.append(f"{dn} (@{h})")
                elif h:
                    member_labels.append(f"@{h}")
            members_str = ", ".join(sorted(set(member_labels))) if member_labels else "unknown"

        sender_name = author.get("display_name") or author.get("handle") or "Member"
        sender_handle = author.get("handle") or ""
        sender_str = f"{sender_name} (@{sender_handle})" if sender_handle else sender_name
        if self._bot_display_name and self._bot_handle:
            my_tag = f"{self._bot_display_name} (@{self._bot_handle})"
        elif self._bot_handle:
            my_tag = f"@{self._bot_handle}"
        else:
            my_tag = "me"

        session_key = f"{ch_id}:thread:{thread_root_id}" if thread_root_id else ch_id
        prev_sig = self._initialized_sessions.get(session_key)
        self._initialized_sessions[session_key] = members_str

        lines: list[str] = []
        if prev_sig is None:
            thread_part = f" | thread={thread_root_id}" if thread_root_id else ""
            lines.append(
                f"[bbchat session: you={my_tag} | room={room_label} | members={members_str}{thread_part}]"
            )
        elif prev_sig != members_str:
            lines.append(f"[bbchat members: {members_str}]")

        if batch_count > 1:
            if explicit_mentions:
                lines.append(f"[mentions: {', '.join(explicit_mentions)}]")
            return ("\n".join(lines) + "\n") if lines else ""

        mentions_part = f" | mentions={', '.join(explicit_mentions)}" if explicit_mentions else ""
        lines.append(f"[msg={msg_id}{mentions_part}]")
        return "\n".join(lines) + f"\n{sender_str}: "

    async def _fetch_live_room_snapshot(
        self,
        channel_id: str,
        thread_root_id: Optional[str],
        items: list[dict[str, Any]],
    ) -> tuple[list[str], list[str]]:
        item_ids = {str(it.get("msg_id") or "") for it in items}
        created_dates = sorted(
            str(it.get("created_at") or "") for it in items if it.get("created_at")
        )
        oldest_ts = created_dates[0] if created_dates else ""
        room_update_lines: list[str] = []
        active_typers: list[str] = []
        try:
            msgs: list[dict[str, Any]] = []
            if thread_root_id:
                data = await self._api("GET", f"/v1/messages/{thread_root_id}?include_thread=true")
                if isinstance(data, dict):
                    if isinstance(data.get("message"), dict):
                        msgs.append(data["message"])
                    if isinstance(data.get("replies"), list):
                        msgs.extend(data["replies"])
            else:
                raw = await self._api("GET", f"/v1/channels/{channel_id}/messages?limit=15")
                if isinstance(raw, list):
                    msgs = raw
                elif isinstance(raw, dict) and isinstance(raw.get("messages"), list):
                    msgs = raw["messages"]
            typers = await self._get_active_typers(channel_id, thread_root_id)
            filtered = [
                m
                for m in msgs
                if isinstance(m, dict)
                and m.get("id")
                and str(m["id"]) not in item_ids
                and (not oldest_ts or not m.get("created_at") or str(m["created_at"]) >= oldest_ts)
            ]
            filtered.sort(key=lambda m: str(m.get("created_at") or ""))
            for m in filtered[-8:]:
                aid = str(m.get("author_id") or m.get("sender_id") or "")
                txt = str(m.get("plain_text") or m.get("text") or "").strip()
                if txt and not is_hermes_system_notice(txt):
                    u = await self._get_user(aid)
                    dn = u.get("display_name") or u.get("handle") or aid
                    h = u.get("handle") or aid
                    room_update_lines.append(f"- {dn} (@{h}): {txt}")
            for t in typers:
                if str(t.get("user_id") or "") != self._bot_user_id:
                    h = str(t.get("handle") or "")
                    dn = str(t.get("display_name") or h)
                    active_typers.append(f"{dn} (@{h})")
        except Exception:
            pass
        return room_update_lines, active_typers

    async def _dispatch_items(self, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        latest = items[-1]
        ch = latest["ch"]
        channel_id = latest["channel_id"]
        ch_name = latest["ch_name"]
        ch_kind = latest["ch_kind"]
        is_direct_1on1 = latest["is_direct_1on1"]
        thread_root_id = latest["thread_root_id"]
        effective_thread_id = latest["effective_thread_id"]
        author = latest["author"]
        author_id = latest["author_id"]
        author_handle = latest["author_handle"]
        msg = latest["msg"]
        msg_id = latest["msg_id"]
        chat_type = _CHANNEL_KIND_TO_CHAT_TYPE.get(ch_kind, "channel")

        room_update_lines: list[str] = []
        active_typers: list[str] = []
        is_slash = len(items) == 1 and latest["clean_text"].startswith("/")
        if not is_direct_1on1 and not is_slash:
            room_update_lines, active_typers = await self._fetch_live_room_snapshot(
                channel_id, str(thread_root_id) if thread_root_id else None, items
            )

        if len(items) == 1:
            clean_text = latest["clean_text"]
            if not clean_text.startswith("/") and not is_direct_1on1:
                header = await self._build_room_context_header(
                    ch,
                    author,
                    msg_id,
                    latest["explicit_mentions"],
                    str(thread_root_id) if thread_root_id else None,
                    1,
                )
                text = header + clean_text
            else:
                text = clean_text
        else:
            all_mentions = list(dict.fromkeys(m for it in items for m in it["explicit_mentions"]))
            lines = []
            for it in items:
                a = it["author"]
                dn = a.get("display_name") or a.get("handle") or "Member"
                h = a.get("handle") or ""
                who = f"{dn} (@{h})" if h else dn
                lines.append(f"- {who} [msg={it['msg_id']}]: {it['clean_text']}")
            header = await self._build_room_context_header(
                ch,
                author,
                msg_id,
                all_mentions,
                str(thread_root_id) if thread_root_id else None,
                len(items),
            )
            text = header + "\n".join(lines)

        if not is_direct_1on1 and not is_slash:
            if room_update_lines:
                room_update_lines = [ln for ln in room_update_lines if ln not in text]
            update_block = format_room_update_block(room_update_lines, active_typers)
            if update_block:
                text = text + update_block

        source = self.build_source(
            chat_id=channel_id,
            chat_name=ch_name,
            chat_type=chat_type,
            user_id=author_id,
            user_name=author_handle,
            thread_id=effective_thread_id,
            message_id=msg_id,
            is_bot=False,
        )
        # Keep one unified Hermes session per shared room (Group DM / channel) across all
        # participants while preserving user_id for auth/audit, matching our session-init header.
        if not is_direct_1on1 and hasattr(source, "shared_session"):
            source.shared_session = True
        msg_type = MessageType.COMMAND if text.startswith("/") else MessageType.TEXT
        event = MessageEvent(
            text=text,
            message_type=msg_type,
            source=source,
            raw_message=msg,
            message_id=msg_id,
        )
        await self.handle_message(event)

    def _record_peer_typing(self, channel_id: str, thread_root_id: Optional[str], user_id: str) -> None:
        if not channel_id or not user_id or user_id == self._bot_user_id:
            return
        bucket = str(thread_root_id or channel_id)
        self._peer_typing.setdefault(bucket, {})[user_id] = time.monotonic() + 5.5

    def _clear_peer_typing(self, bucket: str, user_id: str) -> None:
        peers = self._peer_typing.get(bucket)
        if not peers:
            return
        peers.pop(user_id, None)
        if not peers:
            self._peer_typing.pop(bucket, None)

    async def _is_peer_typing(
        self,
        bucket: str,
        channel_id: str = "",
        thread_root_id: Optional[str] = None,
    ) -> bool:
        peers = self._peer_typing.get(bucket)
        if peers:
            now = time.monotonic()
            for uid in [k for k, exp in peers.items() if exp <= now]:
                peers.pop(uid, None)
            if peers:
                return True
            self._peer_typing.pop(bucket, None)
        if channel_id:
            typers = await self._get_active_typers(channel_id, thread_root_id)
            if any(str(t.get("user_id") or "") != self._bot_user_id for t in typers):
                return True
        return False

    def _schedule_batch_flush(self, bucket: str, delay_s: float) -> None:
        entry = self._pending_batches.get(bucket)
        if not entry:
            return
        if entry.get("task"):
            entry["task"].cancel()

        async def _delayed() -> None:
            try:
                await asyncio.sleep(delay_s)
                await self._flush_batch(bucket)
            except asyncio.CancelledError:
                pass

        entry["task"] = asyncio.create_task(_delayed())

    def _spawn_serialized_dispatch(self, bucket: str, items: list[dict[str, Any]]) -> None:
        async def _runner() -> None:
            lock = self._room_locks.setdefault(bucket, asyncio.Lock())
            async with lock:
                self._busy_rooms.add(bucket)
                latest = items[-1]
                ch_id = latest["channel_id"]
                thr_id = latest["effective_thread_id"]
                self._last_inbound_msg_id[bucket] = latest["msg_id"]

                async def _typing_keepalive() -> None:
                    try:
                        while True:
                            await self.send_typing(ch_id, {"thread_id": thr_id})
                            await asyncio.sleep(4.0)
                    except asyncio.CancelledError:
                        pass

                typing_task = asyncio.create_task(_typing_keepalive())
                try:
                    await self._dispatch_items(items)
                except Exception as exc:
                    logger.error("BotBrain Chat: serialized room turn failed in %s: %s", bucket, exc)
                finally:
                    typing_task.cancel()
                    self._busy_rooms.discard(bucket)
                    self._last_room_activity[bucket] = time.monotonic()
                    if bucket in self._pending_batches:
                        self._schedule_batch_flush(bucket, self._group_debounce_ms / 1000.0)

        task = asyncio.create_task(_runner())
        self._active_turn_tasks.add(task)
        task.add_done_callback(self._active_turn_tasks.discard)

    async def _flush_batch(self, bucket: str) -> None:
        if bucket in self._busy_rooms:
            return
        entry = self._pending_batches.get(bucket)
        if not entry:
            return
        now = time.monotonic()
        max_hold_s = max(self._group_debounce_ms, self._typing_hold_max_ms) / 1000.0
        waited = now - entry.get("first_at", now)
        latest = entry["items"][-1] if entry.get("items") else {}
        ch_id = str(latest.get("channel_id") or "")
        thr_id = str(latest["thread_root_id"]) if latest.get("thread_root_id") else None
        if await self._is_peer_typing(bucket, ch_id, thr_id) and waited < max_hold_s:
            step_base = max(0.025, self._typing_step_ms / 1000.0)
            jittered = step_base * (0.85 + random.random() * 0.4)
            step = max(0.025, min(jittered, max_hold_s - waited))
            self._schedule_batch_flush(bucket, step)
            return
        self._pending_batches.pop(bucket, None)
        self._last_room_activity[bucket] = now
        self._spawn_serialized_dispatch(bucket, entry["items"])

    async def _handle_ws_frame(self, frame: dict[str, Any]) -> None:
        if frame.get("type") != "event":
            return
        seq = frame.get("seq")
        if isinstance(seq, int) and seq > 0:
            self._last_event_seq = max(self._last_event_seq or 0, seq)

        event_type = frame.get("event_type")
        payload = frame.get("payload") or {}

        if event_type == "channel_upserted" and isinstance(payload.get("channel"), dict):
            ch = payload["channel"]
            if ch.get("id"):
                self._channels_cache[ch["id"]] = ch
            return
        if event_type == "user_updated" and isinstance(payload.get("user"), dict):
            u = payload["user"]
            if u.get("id"):
                self._users_cache[u["id"]] = u
            return
        if event_type == "typing_started" and payload.get("channel_id") and payload.get("user_id"):
            self._record_peer_typing(
                str(payload["channel_id"]),
                str(payload["thread_root_id"]) if payload.get("thread_root_id") else None,
                str(payload["user_id"]),
            )
            return
        if event_type != "message_created":
            return

        msg = payload.get("message")
        if not isinstance(msg, dict):
            return

        msg_id = str(msg.get("id", ""))
        author_id = str(msg.get("author_id", ""))
        channel_id = str(msg.get("channel_id", ""))
        if not msg_id or not channel_id:
            return

        # Ignore our own messages and duplicates
        if author_id == self._bot_user_id or self._dedup.is_duplicate(msg_id):
            return

        ch = await self._get_channel(channel_id)
        member_ids = [str(uid) for uid in (ch.get("member_ids") or [])]
        if self._bot_user_id and member_ids and self._bot_user_id not in member_ids:
            return
        ch_kind = str(ch.get("kind", "public"))
        ch_name = str(ch.get("name", channel_id))
        is_direct_1on1 = ch_kind == "direct"
        is_group_dm = ch_kind == "group_direct"
        is_any_dm = is_direct_1on1 or is_group_dm
        plain_text = str(msg.get("plain_text", "") or "").strip()
        thread_root_id = msg.get("thread_root_id")

        # Ignore empty messages and automated Hermes busy/interrupt status notices
        if not plain_text or is_hermes_system_notice(plain_text):
            return

        # Channel whitelist check (matches by UUID or channel name; applies to channels)
        allowed_channels = _csv_set(
            _extra_or_secret(self.config.extra, "allowed_channels", "BBCHAT_ALLOWED_CHANNELS", "", blank_is_unset=False)
        )
        if allowed_channels and not is_any_dm:
            if channel_id.lower() not in allowed_channels and ch_name.lower() not in allowed_channels:
                return

        direct_mention = self._is_direct_mention(plain_text, msg.get("body"))
        has_mention = direct_mention or self._mentions_me(plain_text, msg.get("body"))
        other_mentions = self._extract_other_mentions(plain_text)

        auto_join_threads = _truthy(
            _extra_or_secret(self.config.extra, "auto_join_threads", "BBCHAT_AUTO_JOIN_THREADS", "true"),
            default=True,
        )
        in_participated_thread = bool(
            auto_join_threads and thread_root_id and str(thread_root_id) in self._participated_threads
        )

        # Configurable room wakeup modes:
        # - 1-on-1 direct DM: always wakes
        # - Group DM: BBCHAT_GROUP_DM_MODE = organic (default) | mention
        # - Channel:  BBCHAT_CHANNEL_MODE = mention (default) | organic | always
        group_dm_mode = str(
            _extra_or_secret(self.config.extra, "group_dm_mode", "BBCHAT_GROUP_DM_MODE", "organic")
        ).strip().lower()

        raw_channel_mode = str(
            _extra_or_secret(self.config.extra, "channel_mode", "BBCHAT_CHANNEL_MODE", "")
        ).strip().lower()
        if not raw_channel_mode:
            require_mention = _truthy(
                _extra_or_secret(self.config.extra, "require_mention", "BBCHAT_REQUIRE_MENTION", "true"),
                default=True,
            )
            channel_mode = "mention" if require_mention else "organic"
        else:
            channel_mode = raw_channel_mode

        if is_group_dm:
            if group_dm_mode == "mention" and not has_mention and not in_participated_thread:
                return
        elif not is_direct_1on1:
            free_channels = _csv_set(
                _extra_or_secret(
                    self.config.extra, "free_response_channels", "BBCHAT_FREE_RESPONSE_CHANNELS", "", blank_is_unset=False
                )
            )
            is_free = channel_id.lower() in free_channels or ch_name.lower() in free_channels
            if channel_mode == "mention" and not is_free and not has_mention and not in_participated_thread:
                return

        # Universal safety circuit-breaker for unmentioned replies in multi-participant rooms/threads
        bucket = str(thread_root_id) if thread_root_id else channel_id
        self._clear_peer_typing(bucket, author_id)
        if has_mention:
            self._unmentioned_reply_times.pop(bucket, None)
        elif not is_direct_1on1:
            max_burst = int(
                _extra_or_secret(self.config.extra, "max_unmentioned_burst", "BBCHAT_MAX_UNMENTIONED_BURST", "6")
            )
            if max_burst > 0:
                now = time.monotonic()
                recent = [t for t in self._unmentioned_reply_times.get(bucket, []) if now - t < 60.0]
                self._unmentioned_reply_times[bucket] = recent
                if len(recent) >= max_burst:
                    logger.info(
                        "BotBrain Chat: circuit-breaker pausing unmentioned auto-wake in %s (%d replies in 60s)",
                        bucket,
                        len(recent),
                    )
                    return

        clean_text = self._strip_my_mention(plain_text) if has_mention else plain_text
        if not clean_text:
            return

        # Determine thread_id for Hermes session isolation & reply routing
        effective_thread_id: Optional[str] = str(thread_root_id) if thread_root_id else None
        if not effective_thread_id and not is_any_dm and self._reply_mode == "thread":
            effective_thread_id = msg_id

        # Mid-thread cold-start context backfill
        if thread_root_id:
            prefix = await self._fetch_thread_context_prefix(str(thread_root_id), msg_id)
            if prefix:
                clean_text = prefix + clean_text
            self._participated_threads.add(str(thread_root_id))
        elif effective_thread_id:
            self._participated_threads.add(effective_thread_id)
            self._backfilled_threads.add(effective_thread_id)

        author = await self._get_user(author_id)
        author_handle = str(author.get("handle") or author_id)
        explicit_mentions: list[str] = []
        if has_mention and self._bot_handle:
            explicit_mentions.append(f"@{self._bot_handle}")
        explicit_mentions.extend(other_mentions)

        item = {
            "ch": ch,
            "channel_id": channel_id,
            "ch_name": ch_name,
            "ch_kind": ch_kind,
            "is_direct_1on1": is_direct_1on1,
            "thread_root_id": thread_root_id,
            "effective_thread_id": effective_thread_id,
            "author": author,
            "author_id": author_id,
            "author_handle": author_handle,
            "msg": msg,
            "msg_id": msg_id,
            "clean_text": clean_text,
            "explicit_mentions": explicit_mentions,
            "direct_mention": direct_mention,
            "created_at": str(msg.get("created_at") or ""),
        }

        if is_direct_1on1 or clean_text.startswith("/"):
            self._spawn_serialized_dispatch(bucket, [item])
            return

        now = time.monotonic()
        debounce_s = self._group_debounce_ms / 1000.0
        pending = self._pending_batches.get(bucket)
        busy = bucket in self._busy_rooms

        recently_participated = (now - self._last_spoke_at.get(bucket, 0.0)) < 300.0
        delay_ms = compute_stagger_delay_ms(
            is_direct=False,
            direct_mention=direct_mention,
            recently_participated=recently_participated,
            min_ms=self._stagger_min_ms,
            max_ms=self._stagger_max_ms,
        )

        # Direct @self_handle mention (or explicit 0ms stagger + 0ms debounce) dispatches immediately when idle
        if not busy and pending is None and (direct_mention or (delay_ms == 0 and debounce_s == 0)):
            self._last_room_activity[bucket] = now
            self._spawn_serialized_dispatch(bucket, [item])
            return

        # Always buffer & stagger non-direct shared-room/broadcast messages so peers spread out organically
        if pending is None:
            pending = {"items": [], "task": None, "first_at": now}
            self._pending_batches[bucket] = pending
        pending["items"].append(item)
        if not busy:
            delay_s = min(0.25, debounce_s) if direct_mention else max(0.0, delay_ms / 1000.0)
            self._schedule_batch_flush(bucket, delay_s)


# --- Standalone out-of-process sender (for cron & send_message outside gateway) ---

async def _standalone_send(
    pconfig: Any,
    chat_id: str,
    message: str,
    *,
    thread_id: Optional[str] = None,
    media_files: Optional[list[Any]] = None,
    force_document: bool = False,
) -> dict[str, Any]:
    if is_silent_no_reply(message) or is_hermes_system_notice(message):
        logger.info("BotBrain Chat standalone send: suppressing internal/silent notice for %s", chat_id)
        return {"ok": True, "suppressed": True}

    try:
        import aiohttp
    except ImportError:
        return send_error("aiohttp not installed. Run: pip install aiohttp")

    extra = dict(getattr(pconfig, "extra", None) or {})
    if getattr(pconfig, "token", None):
        extra["token"] = pconfig.token
    base_url, token = resolve_bbchat_credentials(extra)
    if not base_url or not token:
        return send_error("BotBrain Chat standalone send: BBCHAT_URL and BBCHAT_TOKEN must be set")

    inst_id = load_installation_id(env_override=extra.get("installation_id"))
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-BBChat-Client": BBCHAT_CLIENT_ID,
        "User-Agent": BBCHAT_CLIENT_ID,
    }
    if inst_id:
        headers["X-BBChat-Installation-Id"] = inst_id
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            target_id = chat_id.strip().lstrip("#")
            if not (len(target_id) == 36 and target_id.count("-") == 4):
                async with session.get(
                    f"{base_url}/v1/channels?q={_quote(target_id, safe='')}&limit=25",
                    headers=headers,
                ) as ch_resp:
                    if not inst_id:
                        saved_id = save_installation_id(ch_resp.headers.get("X-BBChat-Installation-Id"))
                        if saved_id:
                            inst_id = saved_id
                            headers["X-BBChat-Installation-Id"] = saved_id
                    if ch_resp.status == 200:
                        chans = await ch_resp.json()
                        for ch in chans:
                            if str(ch.get("name", "")).lower() == target_id.lower():
                                target_id = str(ch["id"])
                                break
            payload = {
                "body": markdown_to_richtext(message),
                "thread_root_id": thread_id,
                "broadcast_to_channel": False,
                "client_mutation_id": str(uuid.uuid4()),
                "attachments": [],
            }
            async with session.post(
                f"{base_url}/v1/channels/{target_id}/messages",
                headers=headers,
                json=payload,
            ) as resp:
                if not inst_id:
                    save_installation_id(resp.headers.get("X-BBChat-Installation-Id"))
                if resp.status >= 400:
                    body = await resp.text()
                    return send_error(f"BotBrain Chat API error ({resp.status}): {body[:300]}")
                data = await resp.json()
            return {"success": True, "platform": "bbchat", "chat_id": target_id, "message_id": data.get("id")}
    except Exception as exc:
        return send_error(f"BotBrain Chat send failed: {exc}")


# --- Interactive setup wizard ---

def interactive_setup() -> None:
    from hermes_cli.cli_output import print_header, print_info, print_success, prompt
    from hermes_cli.config import save_env_value

    print_header("BotBrain Chat")
    print_info("Connect Hermes natively to any self-hosted BotBrain Chat server using a Personal Access Token (bbpat_...).")
    url = prompt("BotBrain Chat server URL (e.g. http://localhost:8080 or https://chat.example.com)")
    if url:
        save_env_value("BBCHAT_URL", url.rstrip("/"))
    token = prompt("Personal Access Token (bbpat_...)", password=True)
    if not token:
        return
    save_env_value("BBCHAT_TOKEN", token.strip())
    allow_all = prompt("Allow all workspace members to message this agent? (true/false) [true]") or "true"
    save_env_value("BBCHAT_ALLOW_ALL_USERS", allow_all.strip().lower())
    reply_mode = prompt("Channel reply mode: thread or off [thread]") or "thread"
    save_env_value("BBCHAT_REPLY_MODE", reply_mode.strip().lower())
    print_success("BotBrain Chat configured! Restart the gateway with: hermes gateway restart")


# --- Env & YAML config bridges ---

_ENV_SPEC = (
    ("BBCHAT_URL", "url", str),
    ("BBCHAT_TOKEN", "token", str),
    ("BBCHAT_PROFILE", "profile", str),
    ("BBCHAT_CONFIG_PATH", "config_path", str),
    ("BBCHAT_REPLY_MODE", "reply_mode", str),
    ("BBCHAT_REQUIRE_MENTION", "require_mention", str),
    ("BBCHAT_GROUP_DM_MODE", "group_dm_mode", str),
    ("BBCHAT_CHANNEL_MODE", "channel_mode", str),
    ("BBCHAT_AUTO_JOIN_THREADS", "auto_join_threads", str),
    ("BBCHAT_FREE_RESPONSE_CHANNELS", "free_response_channels", str),
    ("BBCHAT_ALLOWED_CHANNELS", "allowed_channels", str),
    ("BBCHAT_THREAD_BACKFILL_LIMIT", "thread_backfill_limit", str),
    ("BBCHAT_MAX_UNMENTIONED_BURST", "max_unmentioned_burst", str),
    ("BBCHAT_TYPING_HOLD_MAX_MS", "typing_hold_max_ms", str),
    ("BBCHAT_STAGGER_MIN_MS", "stagger_min_ms", str),
    ("BBCHAT_STAGGER_MAX_MS", "stagger_max_ms", str),
    ("BBCHAT_INSTALLATION_ID", "installation_id", str),
)

_YAML_BRIDGE = (
    ("url", "BBCHAT_URL", "str"),
    ("token", "BBCHAT_TOKEN", "str"),
    ("profile", "BBCHAT_PROFILE", "str"),
    ("installation_id", "BBCHAT_INSTALLATION_ID", "str"),
    ("reply_mode", "BBCHAT_REPLY_MODE", "lower"),
    ("require_mention", "BBCHAT_REQUIRE_MENTION", "lower"),
    ("group_dm_mode", "BBCHAT_GROUP_DM_MODE", "lower"),
    ("channel_mode", "BBCHAT_CHANNEL_MODE", "lower"),
    ("auto_join_threads", "BBCHAT_AUTO_JOIN_THREADS", "lower"),
    ("free_response_channels", "BBCHAT_FREE_RESPONSE_CHANNELS", "csv"),
    ("allowed_channels", "BBCHAT_ALLOWED_CHANNELS", "csv"),
    ("max_unmentioned_burst", "BBCHAT_MAX_UNMENTIONED_BURST", "str"),
    ("typing_hold_max_ms", "BBCHAT_TYPING_HOLD_MAX_MS", "str"),
    ("stagger_min_ms", "BBCHAT_STAGGER_MIN_MS", "str"),
    ("stagger_max_ms", "BBCHAT_STAGGER_MAX_MS", "str"),
)


def _env_enablement() -> Optional[dict[str, Any]]:
    extra = _seed_extra_from_env(_ENV_SPEC, home_env="BBCHAT_HOME_CHANNEL")
    if extra:
        return extra
    # Also support ~/.config/bbchat/config.json profile-only configs
    url, token = resolve_bbchat_credentials()
    if url and token:
        return {"url": url, "token": token}
    return None


def _apply_yaml_config(yaml_cfg: dict, bbchat_cfg: dict) -> Optional[dict]:
    return _apply_yaml_bridge(bbchat_cfg, _YAML_BRIDGE)


_PLATFORM_HINT = (
    "You are communicating natively as a first-class teammate inside a BotBrain Chat workspace (Slack-parity self-hosted chat). "
    "Use clean Markdown/Slack formatting (*bold*, _italic_, `inline code`, fenced ```code blocks```, > blockquotes, and lists). "
    "CRITICAL SOCIAL ETIQUETTE (see skill `bbchat-hermes-skill`): In Group DMs, channels, and threads, the first turn opens with a "
    "`[bbchat session: you=... | room=... id=... | members=...]` header, and every turn includes `[msg=<id>]` plus `Sender (@handle): message`. "
    "Judge organically whether the message applies to you: reply warmly and concisely (addressed to the sender) when spoken to directly or when a message is addressed openly to the group/room (no @mention or name required). "
    "Speak ONLY for yourself: never speak on behalf of or summarize another teammate, never 'pass the mic' to another teammate in the room (e.g. never end with 'Alan?' or 'Grace, what about you?'), and do NOT ask follow-up small-talk questions to other teammates/agents in the room. "
    "If a message is directed at someone else, is another teammate/agent greeting or answering the user (even if they mention your name as a room member or say 'Hello Ada and Alice'), "
    "is a closing acknowledgment ('thanks', 'sounds good', '👍', 'I'll pause here'), or the user asks you to stop/pause, respond with ONLY the exact "
    "sentinel `[[NO_REPLY]]` (never post a second greeting back to a teammate like 'Hi Hedy—glad to be here too!' and never write prose like 'No reply needed' or 'Stopped' in a shared room—posting prose wakes other agents!). "
    "For lightweight acknowledgments in shared rooms, you may call `bbchat_react(message_id, '👍')` and then output `[[NO_REPLY]]`. "
    "Use `bbchat_search_messages`, `bbchat_get_thread`, `bbchat_read_channel`, `bbchat_list_channels`, `bbchat_list_users`, and `bbchat_react` "
    "whenever helpful."
)


def register(ctx: Any) -> None:
    """Plugin entry point called by the Hermes plugin loader."""
    from . import gateway_env

    ctx.register_platform(
        name="bbchat",
        label="BotBrain Chat",
        adapter_factory=BotBrainChatAdapter,
        dashboard_description="Connect Hermes natively to self-hosted BotBrain Chat workspaces over real-time WebSocket + REST.",
        docs_url="https://github.com/FredLackeySandbox/bbchat-hermes-plugin",
        dashboard_env_vars=("BBCHAT_URL", "BBCHAT_TOKEN", "BBCHAT_ALLOWED_USERS"),
        check_fn=check_bbchat_requirements,
        validate_config=validate_bbchat_config,
        is_connected=_is_connected,
        required_env=["BBCHAT_URL", "BBCHAT_TOKEN"],
        install_hint="pip install aiohttp",
        setup_fn=interactive_setup,
        env_enablement_fn=_env_enablement,
        apply_yaml_config_fn=_apply_yaml_config,
        cron_deliver_env_var="BBCHAT_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        max_message_length=MAX_MESSAGE_LENGTH,
        emoji="🧠",
        allow_update_command=True,
        platform_hint=_PLATFORM_HINT,
        display_tier="medium",
        env_enable_credentials=gateway_env.ENV_ENABLE_CREDENTIALS,
        **gateway_env.AUTHZ,
    )
    register_bbchat_tools(ctx)
