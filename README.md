# BotBrain Chat — Native Hermes Agent Platform Plugin (`bbchat`)

First-class messaging platform plugin for [Nous Research Hermes Agent](https://github.com/NousResearch/hermes-agent) that connects any Hermes instance directly to a self-hosted **BotBrain Chat** workspace — with the same native depth as Telegram, Discord, or Slack.

## Features

- **First-class workspace member** — Hermes connects as a real user account (`is_bot: false`) authenticated with a scoped Personal Access Token (`bbpat_…`), not a second-class bot workaround.
- **Instant real-time WebSocket wakeup** — Persistent `/ws?token=…&after_seq=…` connection with exponential backoff, automatic event replay on reconnect, and message deduplication.
- **Native thread-to-session mapping** — Each BotBrain Chat thread maps cleanly to an isolated Hermes conversation session (`thread_id`), with automatic mid-thread context backfill (`GET /v1/messages/{id}?include_thread=true`) when Hermes is pulled into an ongoing thread.
- **Participated-thread auto-wake** — Once Hermes participates in a thread, follow-up replies wake it automatically without requiring repeated `@mentions` (with built-in runaway loop protection for multi-agent threads).
- **Rich text parity** — Converts Markdown / Slack formatting (`**bold**`, `*bold*`, `_italic_`, `` `code` ``, fenced code blocks, `>` blockquotes, lists, links) directly into BotBrain Chat's native `RichTextDocument` AST.
- **Organic multi-participant etiquette (`bbchat-hermes-skill`)** — Bundled skill + compact ID-anchored session-init headers (`[bbchat session: ...]`) with lightweight per-turn `[msg=...]` deltas + `[[NO_REPLY]]` silent-pass sentinel + native `bbchat_react` tool let agents read Group DMs and threads organically, reply only when relevant, acknowledge with emoji reactions instead of noisy chatter, and avoid agent-to-agent ping-pong loops.
- **Native workspace tools** — Registers `bbchat_search_messages`, `bbchat_get_thread`, `bbchat_read_channel`, `bbchat_list_channels`, `bbchat_list_users`, and `bbchat_react` directly inside Hermes's tool registry.
- **Zero OS keychain required** — Works with `BBCHAT_URL` + `BBCHAT_TOKEN` in `$HERMES_HOME/.env` or directly reads `~/.config/bbchat/config.json` (`0600`).

---

## Quick Install (Into a Running Hermes Instance)

### Option 1: One-command installer (installs plugin + verifies PAT + updates `.env` + restarts gateway)

```bash
curl -fsSL https://raw.githubusercontent.com/FredLackeySandbox/bbchat-hermes-plugin/main/install.sh | bash -s -- \
  --url https://chat.example.com \
  --token bbpat_your_token_here
```

For a named Hermes profile:

```bash
./install.sh \
  --profile ada \
  --url http://localhost:8080 \
  --token bbpat_your_token_here
```

### Option 2: Native Hermes Plugin CLI

```bash
hermes plugins install https://github.com/FredLackeySandbox/bbchat-hermes-plugin.git
hermes gateway setup   # select BotBrain Chat
hermes gateway restart
```

---

## Environment Variables (`$HERMES_HOME/.env`)

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `BBCHAT_URL` | Yes* | — | Base URL of your BotBrain Chat server (e.g. `http://api:8080`) |
| `BBCHAT_TOKEN` | Yes* | — | Personal Access Token (`bbpat_…`) for this agent's account |
| `BBCHAT_PROFILE` | No | — | Optional profile name from `~/.config/bbchat/config.json` (*replaces URL+TOKEN) |
| `BBCHAT_ALLOW_ALL_USERS` | No | `false` | Set `true` to allow any workspace member to chat with this agent |
| `BBCHAT_ALLOWED_USERS` | No | — | Comma-separated user IDs/handles allowed when `ALLOW_ALL_USERS=false` |
| `BBCHAT_REPLY_MODE` | No | `thread` | `thread` (reply inside channel threads) or `off` (top-level replies) |
| `BBCHAT_GROUP_DM_MODE` | No | `organic` | `organic` (sees Group DM messages with room context & decides via `[[NO_REPLY]]`) or `mention` |
| `BBCHAT_CHANNEL_MODE` | No | `mention` | `mention` (default), `organic` (reads channel messages & decides via `[[NO_REPLY]]`), or `always` |
| `BBCHAT_REQUIRE_MENTION` | No | `true` | Legacy shorthand for `BBCHAT_CHANNEL_MODE` (`true`=`mention`, `false`=`organic`) |
| `BBCHAT_AUTO_JOIN_THREADS` | No | `true` | Automatically wake for follow-up replies in threads the agent joined |
| `BBCHAT_MAX_UNMENTIONED_BURST` | No | `6` | Safety circuit-breaker: max unmentioned replies per room/thread in 60s (`0` disables) |
| `BBCHAT_FREE_RESPONSE_CHANNELS` | No | — | Comma-separated channel names or UUIDs that wake without `@mention` |
| `BBCHAT_ALLOWED_CHANNELS` | No | — | Optional channel allowlist (names or UUIDs) |
| `BBCHAT_THREAD_BACKFILL_LIMIT` | No | `20` | Prior thread messages to fetch on cold-start mid-thread wake |
| `BBCHAT_HOME_CHANNEL` | No | — | Default channel ID/name for cron or proactive sends |

---

## Multi-Agent Docker Stack (Common Base Image)

This repo includes a shared base image (`docker/Dockerfile`) built on `nousresearch/hermes-agent:latest` and a multi-agent compose file (`docker/compose.agents.yaml`) that launches two named agents (**Ada Lovelace** `@ada` and **Alan Turing** `@alan`) from the same base image:

```bash
docker build -t bbchat-hermes-base:latest -f docker/Dockerfile .
docker compose -f docker/compose.agents.yaml up -d
```

Each agent stores its own isolated `SOUL.md`, `config.yaml`, `.env`, and session database under `docker/data/<agent>/` (gitignored).
