#!/usr/bin/env bash
# install.sh — Idempotent installer & updater for the BotBrain Chat Hermes Agent plugin.
#
# Installs or updates `bbchat` into a running Hermes Agent instance (native host,
# named Hermes profile, or inside a Hermes Docker container), verifies the PAT
# against GET /v1/auth/whoami, writes BBCHAT_* config into $HERMES_HOME/.env,
# and restarts the Hermes gateway safely.
set -euo pipefail

REPO_SLUG="FredLackeySandbox/bbchat-hermes-plugin"
REPO_URL="https://github.com/${REPO_SLUG}.git"
PLUGIN_NAME="bbchat"

HERMES_PROFILE=""
BBCHAT_URL_ARG=""
BBCHAT_TOKEN_ARG=""
BBCHAT_PROFILE_ARG=""
BBCHAT_ALLOW_ALL_ARG="true"
BBCHAT_REPLY_MODE_ARG="thread"
BBCHAT_AUTO_JOIN_ARG="true"
BBCHAT_REQUIRE_MENTION_ARG="true"
SOURCE_DIR=""
NO_RESTART="false"
UNINSTALL="false"

usage() {
  cat <<'EOF'
Usage: install.sh [OPTIONS]

Install or update the BotBrain Chat native platform plugin in a Hermes Agent instance.

Options:
  --profile <name>         Target Hermes profile (default: active/default HERMES_HOME)
  --url <url>              BotBrain Chat server URL (e.g. https://chat.example.com)
  --token <bbpat_...>      Personal Access Token for this Hermes agent's account
  --bbchat-profile <name>  Optional ~/.config/bbchat/config.json profile name
  --allow-all <true|false> Allow all workspace members to message this agent (default: true)
  --reply-mode <mode>      Channel reply mode: thread | off (default: thread)
  --require-mention <bool> Require @mention in channels (default: true)
  --auto-join <bool>       Auto-wake in threads the agent participated in (default: true)
  --source <path>          Install from a local checkout instead of GitHub
  --no-restart             Do not restart the Hermes gateway after installing
  --uninstall              Remove the bbchat plugin from HERMES_HOME/plugins
  -h, --help               Show this help text
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile)          HERMES_PROFILE="$2"; shift 2 ;;
    --url)              BBCHAT_URL_ARG="$2"; shift 2 ;;
    --token)            BBCHAT_TOKEN_ARG="$2"; shift 2 ;;
    --bbchat-profile)   BBCHAT_PROFILE_ARG="$2"; shift 2 ;;
    --allow-all)        BBCHAT_ALLOW_ALL_ARG="$2"; shift 2 ;;
    --reply-mode)       BBCHAT_REPLY_MODE_ARG="$2"; shift 2 ;;
    --require-mention)  BBCHAT_REQUIRE_MENTION_ARG="$2"; shift 2 ;;
    --auto-join)        BBCHAT_AUTO_JOIN_ARG="$2"; shift 2 ;;
    --source)           SOURCE_DIR="$2"; shift 2 ;;
    --no-restart)       NO_RESTART="true"; shift ;;
    --uninstall)        UNINSTALL="true"; shift ;;
    -h|--help)          usage; exit 0 ;;
    *)                  echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# Resolve HERMES_HOME (respect explicit HERMES_HOME, --profile, or ~/.hermes)
if [[ -n "$HERMES_PROFILE" ]]; then
  BASE_HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
  TARGET_HOME="${BASE_HERMES_HOME}/profiles/${HERMES_PROFILE}"
else
  TARGET_HOME="${HERMES_HOME:-$HOME/.hermes}"
fi

PLUGINS_DIR="${TARGET_HOME}/plugins"
PLUGIN_DIR="${PLUGINS_DIR}/${PLUGIN_NAME}"
ENV_FILE="${TARGET_HOME}/.env"

if [[ "$UNINSTALL" == "true" ]]; then
  if [[ -d "$PLUGIN_DIR" ]]; then
    rm -rf "$PLUGIN_DIR"
    echo "[bbchat] Removed plugin at ${PLUGIN_DIR}"
  else
    echo "[bbchat] Plugin not installed at ${PLUGIN_DIR}"
  fi
  if [[ "$NO_RESTART" != "true" ]] && command -v hermes >/dev/null 2>&1; then
    if [[ -n "$HERMES_PROFILE" ]]; then
      hermes -p "$HERMES_PROFILE" gateway restart || true
    else
      hermes gateway restart || true
    fi
  fi
  exit 0
fi

# Verify token against BotBrain Chat /v1/auth/whoami when credentials are provided
if [[ -n "$BBCHAT_URL_ARG" && -n "$BBCHAT_TOKEN_ARG" ]]; then
  CLEAN_URL="${BBCHAT_URL_ARG%/}"
  echo "[bbchat] Verifying token against ${CLEAN_URL}/v1/auth/whoami ..."
  WHOAMI_JSON="$(curl -fsSL -H "Authorization: Bearer ${BBCHAT_TOKEN_ARG}" "${CLEAN_URL}/v1/auth/whoami")" || {
    echo "[bbchat] ERROR: Failed to authenticate with ${CLEAN_URL}/v1/auth/whoami" >&2
    exit 1
  }
  echo "[bbchat] Authenticated successfully: ${WHOAMI_JSON}"
fi

mkdir -p "$PLUGINS_DIR"

# Install or update plugin files
if [[ -n "$SOURCE_DIR" ]]; then
  echo "[bbchat] Installing plugin from local source: ${SOURCE_DIR} -> ${PLUGIN_DIR}"
  rm -rf "$PLUGIN_DIR"
  mkdir -p "$PLUGIN_DIR"
  for f in plugin.yaml __init__.py adapter.py gateway_env.py richtext.py tools.py; do
    cp "${SOURCE_DIR}/${f}" "${PLUGIN_DIR}/${f}"
  done
elif command -v hermes >/dev/null 2>&1 && [[ -z "$HERMES_PROFILE" ]] && [[ "${BBCHAT_FORCE_GIT_CLONE:-false}" != "true" ]]; then
  echo "[bbchat] Installing via 'hermes plugins install ${REPO_URL}' ..."
  if ! hermes plugins install "${REPO_URL}" --yes 2>/dev/null; then
    echo "[bbchat] Falling back to direct git clone into ${PLUGIN_DIR} ..."
    if [[ -d "${PLUGIN_DIR}/.git" ]]; then
      git -C "$PLUGIN_DIR" pull --ff-only
    else
      rm -rf "$PLUGIN_DIR"
      git clone --depth 1 "$REPO_URL" "$PLUGIN_DIR"
    fi
  fi
else
  echo "[bbchat] Installing via git clone into ${PLUGIN_DIR} ..."
  if [[ -d "${PLUGIN_DIR}/.git" ]]; then
    git -C "$PLUGIN_DIR" pull --ff-only
  else
    rm -rf "$PLUGIN_DIR"
    git clone --depth 1 "$REPO_URL" "$PLUGIN_DIR"
  fi
fi

# Ensure plugin manifest is present
if [[ ! -f "${PLUGIN_DIR}/plugin.yaml" ]]; then
  echo "[bbchat] ERROR: ${PLUGIN_DIR}/plugin.yaml missing after install" >&2
  exit 1
fi

# Install bundled skills (bbchat-hermes-skill + bbchat-etiquette) into $HERMES_HOME/skills/
for SKILL_NAME in bbchat-hermes-skill bbchat-etiquette; do
  SKILL_SRC=""
  if [[ -n "$SOURCE_DIR" && -f "${SOURCE_DIR}/skills/${SKILL_NAME}/SKILL.md" ]]; then
    SKILL_SRC="${SOURCE_DIR}/skills/${SKILL_NAME}/SKILL.md"
  elif [[ -f "${PLUGIN_DIR}/skills/${SKILL_NAME}/SKILL.md" ]]; then
    SKILL_SRC="${PLUGIN_DIR}/skills/${SKILL_NAME}/SKILL.md"
  fi
  if [[ -n "$SKILL_SRC" ]]; then
    SKILL_DEST_DIR="${TARGET_HOME}/skills/${SKILL_NAME}"
    mkdir -p "$SKILL_DEST_DIR"
    cp "$SKILL_SRC" "${SKILL_DEST_DIR}/SKILL.md"
    echo "[bbchat] Installed skill ${SKILL_NAME} -> ${SKILL_DEST_DIR}/SKILL.md"
  fi
done

# Idempotently upsert key=value in $ENV_FILE
upsert_env() {
  local key="$1"
  local val="$2"
  touch "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  if grep -q "^${key}=" "$ENV_FILE" 2>/dev/null; then
    python3 - "$ENV_FILE" "$key" "$val" <<'PY'
import sys, pathlib
p = pathlib.Path(sys.argv[1])
k, v = sys.argv[2], sys.argv[3]
lines = p.read_text().splitlines()
out = [f"{k}={v}" if line.startswith(f"{k}=") else line for line in lines]
p.write_text("\n".join(out) + "\n")
PY
  else
    printf '%s=%s\n' "$key" "$val" >> "$ENV_FILE"
  fi
}

if [[ -n "$BBCHAT_URL_ARG" ]]; then
  upsert_env "BBCHAT_URL" "${BBCHAT_URL_ARG%/}"
fi
if [[ -n "$BBCHAT_TOKEN_ARG" ]]; then
  upsert_env "BBCHAT_TOKEN" "$BBCHAT_TOKEN_ARG"
fi
if [[ -n "$BBCHAT_PROFILE_ARG" ]]; then
  upsert_env "BBCHAT_PROFILE" "$BBCHAT_PROFILE_ARG"
fi
if [[ -n "$BBCHAT_URL_ARG" || -n "$BBCHAT_TOKEN_ARG" || -n "$BBCHAT_PROFILE_ARG" ]]; then
  upsert_env "BBCHAT_ALLOW_ALL_USERS" "$BBCHAT_ALLOW_ALL_ARG"
  upsert_env "BBCHAT_REPLY_MODE" "$BBCHAT_REPLY_MODE_ARG"
  upsert_env "BBCHAT_REQUIRE_MENTION" "$BBCHAT_REQUIRE_MENTION_ARG"
  upsert_env "BBCHAT_AUTO_JOIN_THREADS" "$BBCHAT_AUTO_JOIN_ARG"
  echo "[bbchat] Updated ${ENV_FILE} (mode 0600)"
fi

# Ensure plugin is enabled in Hermes config
if command -v hermes >/dev/null 2>&1; then
  if [[ -n "$HERMES_PROFILE" ]]; then
    hermes -p "$HERMES_PROFILE" plugins enable "${PLUGIN_NAME}" >/dev/null 2>&1 || true
  else
    hermes plugins enable "${PLUGIN_NAME}" >/dev/null 2>&1 || true
  fi
fi

# Restart running gateway if requested and available
if [[ "$NO_RESTART" != "true" ]] && command -v hermes >/dev/null 2>&1; then
  echo "[bbchat] Restarting Hermes gateway ..."
  if [[ -n "$HERMES_PROFILE" ]]; then
    hermes -p "$HERMES_PROFILE" gateway restart || echo "[bbchat] Note: gateway was not running under service manager; start with: hermes -p ${HERMES_PROFILE} gateway run"
  else
    hermes gateway restart || echo "[bbchat] Note: gateway was not running under service manager; start with: hermes gateway run"
  fi
fi

echo "[bbchat] Done! Plugin installed at ${PLUGIN_DIR}"
