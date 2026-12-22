#!/usr/bin/env python3
"""Local OpenAI-compatible test responder for live BotBrain Chat + Hermes testing.

Zero external API keys required. Speaks standard OpenAI `/v1/models` and
`/v1/chat/completions` (both non-streaming JSON and SSE `stream: true`).

Detects the active Hermes persona from the system prompt (e.g. Ada Lovelace or
Alan Turing), inspects the full conversation history and any mid-thread backfill
context, and crafts crisp, contextual, in-character replies in Markdown/Slack
formatting so real-time chat, threading, session memory, and multi-agent
testing can be verified immediately.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

HOST = os.environ.get("MOCK_LLM_HOST", "0.0.0.0")
PORT = int(os.environ.get("MOCK_LLM_PORT", "8090"))
MODEL_ID = os.environ.get("MOCK_LLM_MODEL", "bbchat-test-model")


def _flatten_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return str(content or "")


def _detect_persona(messages: list[dict[str, Any]]) -> tuple[str, str, str]:
    """Return (name, handle, specialty) inferred from system prompt."""
    sys_text = "\n".join(
        _flatten_content(m.get("content", ""))
        for m in messages
        if m.get("role") == "system"
    )
    low = sys_text.lower()
    if "ada lovelace" in low or "@ada" in low:
        return ("Ada Lovelace", "@ada", "Systems Architecture & Analytical Engines")
    if "alan turing" in low or "@alan" in low:
        return ("Alan Turing", "@alan", "Cryptography, Algorithms & AI Systems")
    return ("Hermes Agent", "@hermes", "General Engineering")


def _extract_latest_user_prompt(raw: str) -> tuple[str, list[str]]:
    """Separate Hermes metadata / thread backfill from the user's actual utterance."""
    thread_lines: list[str] = []
    if "[Thread context — prior messages in this thread:]" in raw:
        m = re.search(
            r"\[Thread context — prior messages in this thread:\](.*?)\[Latest message:\]\s*(.*)",
            raw,
            flags=re.DOTALL,
        )
        if m:
            thread_lines = [ln.strip("- ").strip() for ln in m.group(1).strip().splitlines() if ln.strip()]
            raw = m.group(2).strip()

    # Strip Hermes gateway envelope headers if present (e.g. "[bbchat | #general | alice]: ...")
    cleaned = raw.strip()
    return cleaned, thread_lines


def _build_reply(messages: list[dict[str, Any]]) -> str:
    name, handle, specialty = _detect_persona(messages)
    user_turns = [
        _flatten_content(m.get("content", "")).strip()
        for m in messages
        if m.get("role") == "user"
    ]
    assistant_turns = [
        _flatten_content(m.get("content", "")).strip()
        for m in messages
        if m.get("role") == "assistant"
    ]

    latest_raw = user_turns[-1] if user_turns else ""
    latest, backfilled = _extract_latest_user_prompt(latest_raw)
    low = latest.lower()

    # Keep short snippet of latest message for contextual confirmation
    snippet = re.sub(r"\s+", " ", latest).strip()
    if len(snippet) > 160:
        snippet = snippet[:157] + "..."

    prior_turn_count = len(assistant_turns)

    # Check if user is asking about memory / previous message / recall
    if any(kw in low for kw in ("remember", "earlier", "what did i", "previous", "before", "repeat", "recall", "codeword", "secret word")):
        prior_users = [_extract_latest_user_prompt(u)[0] for u in user_turns[:-1]]
        if backfilled or prior_users:
            memory_items = backfilled + prior_users
            bullet_list = "\n".join(f"- `{item[:120]}`" for item in memory_items[-4:])
            return (
                f"*{name}* (`{handle}`) — yes, I have full thread context ({len(memory_items)} prior message(s) in this session):\n"
                f"{bullet_list}\n\n"
                f"Everything in this thread stays isolated to its own Hermes session."
            )
        return (
            f"*{name}* (`{handle}`) — this is the first message I've seen in this thread so far, "
            f"so tell me what you'd like me to remember and I'll keep it in this thread's session!"
        )

    # Check if user asks who they are / status / intro
    if any(kw in low for kw in ("who are you", "introduce", "hello", "hey", "hi ", "status", "ping", "alive", "online")) or low in {"hi", "hey", "hello", "yo", "ping"}:
        return (
            f"Hello! I'm *{name}* (`{handle}`), running live inside *Hermes Agent* via the native `bbchat` WebSocket plugin.\n"
            f"- *Focus:* {specialty}\n"
            f"- *Session state:* {prior_turn_count} prior reply turn(s) in this thread\n\n"
            f"Reply in this thread (even without mentioning `{handle}`) to test automatic thread session continuity, "
            f"or DM me directly anytime!"
        )

    # Check if user asks for code or formatting test
    if any(kw in low for kw in ("code", "example", "snippet", "rust", "python", "sql")):
        if name.startswith("Ada"):
            return (
                f"*{name}* here — here's a quick analytical example for your request (`{snippet}`):\n"
                "```python\n"
                "def bernoulli_preview(n: int) -> list[int]:\n"
                "    return [k * k for k in range(1, n + 1)]\n"
                "```\n"
                "> Tip: Reply right in this thread and I'll wake up automatically with our full thread history."
            )
        return (
            f"*{name}* here — let's analyze `{snippet}` cleanly:\n"
            "```rust\n"
            "pub fn verify_token_prefix(token: &str) -> bool {\n"
            "    token.starts_with(\"bbpat_\") && token.len() > 20\n"
            "}\n"
            "```\n"
            "> Follow up in this thread anytime — Hermes keeps this thread mapped to a dedicated session."
        )

    # Multi-turn follow-up reply
    if prior_turn_count > 0:
        prev_user = _extract_latest_user_prompt(user_turns[-2])[0] if len(user_turns) >= 2 else ""
        prev_snip = re.sub(r"\s+", " ", prev_user).strip()[:100]
        return (
            f"*{name}* (`{handle}`) — got your follow-up in this thread (turn #{prior_turn_count + 1}):\n"
            f"> {snippet}\n\n"
            f"Building on your previous message (`{prev_snip}`): everything is wired end-to-end — "
            f"real-time WebSocket wakeup, thread session continuity, and BotBrain rich-text rendering are all working."
        )

    # Default contextual first-turn reply
    if backfilled:
        return (
            f"*{name}* (`{handle}`) joining mid-thread — I automatically backfilled *{len(backfilled)}* prior message(s) "
            f"from BotBrain Chat before answering:\n"
            f"> {snippet}\n\n"
            f"From a _{specialty}_ perspective, I'm caught up on the thread and ready for your next step."
        )

    return (
        f"*{name}* (`{handle}`) received your message in real time:\n"
        f"> {snippet}\n\n"
        f"From my _{specialty}_ perspective, that makes sense. "
        f"Feel free to reply directly in this thread (no need to re-tag `{handle}`) and I'll stay in context."
    )


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[mock-llm] {self.address_string()} - {fmt % args}", flush=True)

    def _send_json(self, code: int, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path in {"/health", "/healthz"}:
            self._send_json(200, {"status": "ok", "model": MODEL_ID})
            return
        if self.path.rstrip("/") in {"/v1/models", "/models"}:
            self._send_json(
                200,
                {
                    "object": "list",
                    "data": [
                        {
                            "id": MODEL_ID,
                            "object": "model",
                            "created": 1700000000,
                            "owned_by": "botbrain-local",
                            "context_length": 131072,
                        }
                    ],
                },
            )
            return
        self._send_json(404, {"error": {"message": f"Not found: {self.path}"}})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            req = json.loads(body.decode("utf-8"))
        except Exception as exc:
            self._send_json(400, {"error": {"message": f"Invalid JSON: {exc}"}})
            return

        if self.path.rstrip("/") not in {"/v1/chat/completions", "/chat/completions"}:
            self._send_json(404, {"error": {"message": f"Unsupported endpoint: {self.path}"}})
            return

        messages = req.get("messages") or []
        model = req.get("model") or MODEL_ID
        stream = bool(req.get("stream", False))
        reply_text = _build_reply(messages)
        cid = f"chatcmpl-{uuid.uuid4().hex[:16]}"
        created = int(time.time())

        if stream:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            chunks = [
                {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": reply_text}, "finish_reason": None}],
                },
                {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": max(1, len(reply_text) // 4), "total_tokens": 120 + max(1, len(reply_text) // 4)},
                },
            ]
            for ch in chunks:
                self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        prompt_tokens = max(16, sum(len(_flatten_content(m.get("content", ""))) for m in messages) // 4)
        completion_tokens = max(8, len(reply_text) // 4)
        self._send_json(
            200,
            {
                "id": cid,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": reply_text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            },
        )


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"[mock-llm] Listening on http://{HOST}:{PORT}/v1 (model={MODEL_ID})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
