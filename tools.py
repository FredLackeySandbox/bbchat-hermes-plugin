"""Native Hermes model-callable tools for searching and reading BotBrain Chat context."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from gateway.platforms._shared import get_scoped_secret

BBCHAT_CLIENT_ID = "bbchat-hermes/0.1.0"
INSTALLATION_ID_FILENAME = ".bbchat-installation-id"
_INSTALLATION_ID_RE = re.compile(r"^[A-Za-z0-9]{6,16}$")


def normalize_installation_id(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = str(raw).strip().upper()
    return cleaned if _INSTALLATION_ID_RE.match(cleaned) else None


def resolve_hermes_state_dir() -> Path:
    raw = (os.environ.get("HERMES_HOME") or "").strip()
    return Path(raw) if raw else (Path.home() / ".hermes")


def load_installation_id(
    state_dir: Optional[Path] = None,
    env_override: Optional[str] = None,
) -> Optional[str]:
    for candidate in (
        env_override,
        get_scoped_secret("BBCHAT_INSTALLATION_ID"),
        os.environ.get("BBCHAT_INSTALLATION_ID"),
    ):
        norm = normalize_installation_id(candidate)
        if norm:
            return norm
    try:
        path = (state_dir or resolve_hermes_state_dir()) / INSTALLATION_ID_FILENAME
        if path.is_file():
            return normalize_installation_id(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def save_installation_id(
    raw: Optional[str],
    state_dir: Optional[Path] = None,
) -> Optional[str]:
    norm = normalize_installation_id(raw)
    if not norm:
        return None
    try:
        root = state_dir or resolve_hermes_state_dir()
        root.mkdir(parents=True, exist_ok=True)
        (root / INSTALLATION_ID_FILENAME).write_text(f"{norm}\n", encoding="utf-8")
    except Exception:
        pass
    return norm


def build_ws_hello_frame(
    client_id: str = BBCHAT_CLIENT_ID,
    installation_id: Optional[str] = None,
) -> dict[str, str]:
    frame: dict[str, str] = {"type": "hello", "client": client_id}
    norm = normalize_installation_id(installation_id)
    if norm:
        frame["installation_id"] = norm
    return frame


def resolve_bbchat_credentials(extra: Optional[dict[str, Any]] = None) -> tuple[str, str]:
    """Resolve (base_url, token) from env, config extra, or ~/.config/bbchat/config.json."""
    extra = extra or {}
    url = (get_scoped_secret("BBCHAT_URL") or extra.get("url") or "").strip().rstrip("/")
    token = (get_scoped_secret("BBCHAT_TOKEN") or extra.get("token") or "").strip()
    if url and token:
        return url, token

    # Optional fallback to ~/.config/bbchat/config.json (shared zero-keychain CLI profile store)
    profile_alias = (get_scoped_secret("BBCHAT_PROFILE") or extra.get("profile") or "").strip()
    cfg_path = Path(
        get_scoped_secret("BBCHAT_CONFIG_PATH")
        or extra.get("config_path")
        or (Path.home() / ".config" / "bbchat" / "config.json")
    )
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            profiles = data.get("profiles") or []
            target = profile_alias or data.get("default_profile") or ""
            match = None
            for p in profiles:
                if target and str(p.get("alias", "")).lower() == target.lower():
                    match = p
                    break
            if match is None and len(profiles) == 1:
                match = profiles[0]
            if isinstance(match, dict):
                url = url or str(match.get("server_url", "")).strip().rstrip("/")
                token = token or str(match.get("token", "")).strip()
        except Exception:
            pass
    return url, token


def _http_get_json(path: str, params: Optional[dict[str, Any]] = None) -> Any:
    base_url, token = resolve_bbchat_credentials()
    if not base_url or not token:
        return {"error": "BBCHAT_URL and BBCHAT_TOKEN (or BBCHAT_PROFILE) are not configured."}

    query = ""
    if params:
        clean = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
        if clean:
            query = "?" + urllib.parse.urlencode(clean)

    inst_id = load_installation_id()
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "X-BBChat-Client": BBCHAT_CLIENT_ID,
        "User-Agent": BBCHAT_CLIENT_ID,
    }
    if inst_id:
        headers["X-BBChat-Installation-Id"] = inst_id

    req = urllib.request.Request(
        f"{base_url}{path}{query}",
        headers=headers,
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            if not inst_id:
                save_installation_id(resp.headers.get("X-BBChat-Installation-Id"))
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400]
        return {"error": f"HTTP {exc.code}: {body}"}
    except Exception as exc:
        return {"error": f"Request failed: {exc}"}


def _http_post_json(path: str, payload: dict[str, Any]) -> Any:
    base_url, token = resolve_bbchat_credentials()
    if not base_url or not token:
        return {"error": "BBCHAT_URL and BBCHAT_TOKEN (or BBCHAT_PROFILE) are not configured."}
    inst_id = load_installation_id()
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-BBChat-Client": BBCHAT_CLIENT_ID,
        "User-Agent": BBCHAT_CLIENT_ID,
    }
    if inst_id:
        headers["X-BBChat-Installation-Id"] = inst_id

    req = urllib.request.Request(
        f"{base_url}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            if not inst_id:
                save_installation_id(resp.headers.get("X-BBChat-Installation-Id"))
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {"ok": True}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400]
        return {"error": f"HTTP {exc.code}: {body}"}
    except Exception as exc:
        return {"error": f"Request failed: {exc}"}


def _compact_msg(msg: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": msg.get("id"),
        "channel_id": msg.get("channel_id"),
        "author_id": msg.get("author_id"),
        "text": msg.get("plain_text"),
        "created_at": msg.get("created_at"),
    }
    if msg.get("thread_root_id"):
        out["thread_root_id"] = msg["thread_root_id"]
    if msg.get("is_pinned"):
        out["is_pinned"] = True
    if msg.get("reactions"):
        out["reactions"] = msg["reactions"]
    return out


def _resolve_channel_id(target: str) -> Optional[str]:
    clean = (target or "").strip().lstrip("#")
    if not clean:
        return None
    # UUID check (36 chars with 4 dashes)
    if len(clean) == 36 and clean.count("-") == 4:
        return clean
    chans = _http_get_json("/v1/channels", {"q": clean, "limit": 50})
    if isinstance(chans, list):
        for ch in chans:
            if str(ch.get("name", "")).lower() == clean.lower():
                return ch.get("id")
        if chans:
            return chans[0].get("id")
    return None


def _handle_search_messages(args: dict[str, Any], **kwargs: Any) -> str:
    params = {
        "q": args.get("query"),
        "in": (args.get("channel") or "").lstrip("#") or None,
        "from": (args.get("from_user") or "").lstrip("@") or None,
        "is_pinned": "true" if args.get("pinned_only") else None,
        "limit": min(int(args.get("limit") or 20), 100),
    }
    data = _http_get_json("/v1/search/messages", params)
    if isinstance(data, dict) and "error" in data:
        return json.dumps(data)
    hits = []
    for item in data or []:
        hits.append({
            "channel": item.get("channel_name"),
            "author": item.get("author_handle"),
            "author_name": item.get("author_name"),
            "message": _compact_msg(item.get("message") or {}),
        })
    return json.dumps({"count": len(hits), "results": hits})


def _handle_get_thread(args: dict[str, Any], **kwargs: Any) -> str:
    msg_id = str(args.get("message_id") or "").strip()
    if not msg_id:
        return json.dumps({"error": "message_id is required"})
    data = _http_get_json(f"/v1/messages/{urllib.parse.quote(msg_id, safe='')}", {"include_thread": "true"})
    if isinstance(data, dict) and "error" in data:
        return json.dumps(data)
    return json.dumps({
        "root_message": _compact_msg(data.get("message") or {}),
        "replies": [_compact_msg(r) for r in (data.get("replies") or [])],
    })


def _handle_read_channel(args: dict[str, Any], **kwargs: Any) -> str:
    target = str(args.get("channel") or "").strip()
    ch_id = _resolve_channel_id(target)
    if not ch_id:
        return json.dumps({"error": f"Channel '{target}' not found or not permitted by token scopes."})
    params = {
        "limit": min(int(args.get("limit") or 25), 100),
        "before": args.get("before"),
        "after": args.get("after"),
    }
    data = _http_get_json(f"/v1/channels/{ch_id}/messages", params)
    if isinstance(data, dict) and "error" in data:
        return json.dumps(data)
    return json.dumps({
        "channel_id": ch_id,
        "messages": [_compact_msg(m) for m in (data or [])],
    })


def _handle_list_channels(args: dict[str, Any], **kwargs: Any) -> str:
    params = {
        "q": args.get("query"),
        "kind": args.get("kind"),
        "limit": min(int(args.get("limit") or 50), 200),
    }
    data = _http_get_json("/v1/channels", params)
    if isinstance(data, dict) and "error" in data:
        return json.dumps(data)
    out = [
        {
            "id": c.get("id"),
            "name": c.get("name"),
            "kind": c.get("kind"),
            "topic": c.get("topic"),
            "unread_count": c.get("unread_count"),
            "mention_count": c.get("mention_count"),
        }
        for c in (data or [])
    ]
    return json.dumps({"channels": out})


def _handle_list_users(args: dict[str, Any], **kwargs: Any) -> str:
    params = {
        "q": args.get("query"),
        "limit": min(int(args.get("limit") or 50), 200),
    }
    data = _http_get_json("/v1/users", params)
    if isinstance(data, dict) and "error" in data:
        return json.dumps(data)
    out = [
        {
            "id": u.get("id"),
            "handle": u.get("handle"),
            "display_name": u.get("display_name"),
            "email": u.get("email"),
            "title": u.get("title"),
            "role": u.get("role"),
            "presence": u.get("presence"),
        }
        for u in (data or [])
    ]
    return json.dumps({"users": out})


def _tools_available() -> bool:
    url, token = resolve_bbchat_credentials()
    return bool(url and token)


_COMMON_EMOJI_SHORTCODES = {
    "👍": "+1",
    "👎": "-1",
    "👀": "eyes",
    "✅": "white_check_mark",
    "❤️": "heart",
    "❤": "heart",
    "🔥": "fire",
    "🎉": "tada",
    "🙌": "raised_hands",
    "🚀": "rocket",
    "😂": "joy",
    "💡": "bulb",
    "🙏": "pray",
    "👋": "wave",
    "✨": "sparkles",
}


def _handle_react(args: dict[str, Any], **kwargs: Any) -> str:
    msg_id = str(args.get("message_id") or "").strip()
    emoji = str(args.get("emoji") or "").strip()
    shortcode = str(args.get("shortcode") or "").strip().strip(":")
    if not msg_id or not emoji:
        return json.dumps({"error": "message_id and emoji are required"})
    if not shortcode:
        shortcode = _COMMON_EMOJI_SHORTCODES.get(emoji, re.sub(r"[^a-zA-Z0-9_+-]+", "_", emoji).strip("_") or "emoji")
    data = _http_post_json(f"/v1/messages/{msg_id}/reactions", {"emoji": emoji, "shortcode": shortcode})
    return json.dumps({"ok": True, "message_id": msg_id, "emoji": emoji, "shortcode": shortcode, "result": data}, ensure_ascii=False)


def register_bbchat_tools(ctx: Any) -> None:
    """Register BotBrain Chat search, thread, channel, and user lookup tools on PluginContext."""
    specs: list[tuple[str, str, dict[str, Any], Callable[..., str]]] = [
        (
            "bbchat_search_messages",
            "Search messages across permitted BotBrain Chat channels and DMs.",
            {
                "name": "bbchat_search_messages",
                "description": "Search historical messages across permitted BotBrain Chat channels and DMs to find associated context.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search text"},
                        "channel": {"type": "string", "description": "Optional channel name (bare, e.g. engineering)"},
                        "from_user": {"type": "string", "description": "Optional author handle (e.g. alice)"},
                        "pinned_only": {"type": "boolean", "description": "Only return pinned messages"},
                        "limit": {"type": "integer", "description": "Max results (default 20, max 100)"},
                    },
                },
            },
            _handle_search_messages,
        ),
        (
            "bbchat_get_thread",
            "Fetch a BotBrain Chat message and all replies in its thread.",
            {
                "name": "bbchat_get_thread",
                "description": "Fetch a single BotBrain Chat message by UUID along with every reply in its thread.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "message_id": {"type": "string", "description": "Root or reply message UUID"},
                    },
                    "required": ["message_id"],
                },
            },
            _handle_get_thread,
        ),
        (
            "bbchat_read_channel",
            "Read recent messages from a permitted BotBrain Chat channel.",
            {
                "name": "bbchat_read_channel",
                "description": "Read recent messages from a permitted BotBrain Chat channel by name or UUID.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "channel": {"type": "string", "description": "Channel name (e.g. general) or UUID"},
                        "limit": {"type": "integer", "description": "Number of messages to fetch (default 25)"},
                        "before": {"type": "string", "description": "Optional message UUID cursor to paginate older messages"},
                        "after": {"type": "string", "description": "Optional message UUID cursor to paginate newer messages"},
                    },
                    "required": ["channel"],
                },
            },
            _handle_read_channel,
        ),
        (
            "bbchat_list_channels",
            "List permitted BotBrain Chat channels and unread counts.",
            {
                "name": "bbchat_list_channels",
                "description": "List or search BotBrain Chat channels permitted by this agent's token.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Optional filter query"},
                        "kind": {"type": "string", "description": "Optional kind: public, private, direct, group_direct"},
                        "limit": {"type": "integer", "description": "Max channels (default 50)"},
                    },
                },
            },
            _handle_list_channels,
        ),
        (
            "bbchat_list_users",
            "List or search workspace teammates in BotBrain Chat.",
            {
                "name": "bbchat_list_users",
                "description": "List or search people in the BotBrain Chat workspace by name, handle, or email.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Optional search filter"},
                        "limit": {"type": "integer", "description": "Max users (default 50)"},
                    },
                },
            },
            _handle_list_users,
        ),
        (
            "bbchat_react",
            "Add or toggle an emoji reaction on a BotBrain Chat message without posting a chat reply.",
            {
                "name": "bbchat_react",
                "description": (
                    "Add or toggle an emoji reaction (e.g. 👍, 👀, ✅, 🎉) on a BotBrain Chat message. "
                    "Prefer this paired with [[NO_REPLY]] for lightweight acknowledgments so you don't spam the room or wake other agents."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "message_id": {"type": "string", "description": "Target message UUID"},
                        "emoji": {"type": "string", "description": "Unicode emoji character (e.g. 👍, 👀, ✅)"},
                        "shortcode": {"type": "string", "description": "Optional shortcode without colons (e.g. +1, eyes, white_check_mark)"},
                    },
                    "required": ["message_id", "emoji"],
                },
            },
            _handle_react,
        ),
    ]

    for name, desc, schema, handler in specs:
        ctx.register_tool(
            name=name,
            toolset="bbchat",
            schema=schema,
            handler=handler,
            check_fn=_tools_available,
            description=desc,
            emoji="💬",
            default_platforms=("bbchat",),
        )
