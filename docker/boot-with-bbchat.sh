#!/bin/sh
# Boot wrapper inside the common bbchat-hermes-base image.
# Ensures the bbchat plugin is synced into $HERMES_HOME/plugins/bbchat and enabled
# before exec'ing `hermes "$@"`.
set -eu

HERMES_HOME_DIR="${HERMES_HOME:-/opt/data}"
PLUGIN_DEST="${HERMES_HOME_DIR}/plugins/bbchat"

mkdir -p "${HERMES_HOME_DIR}/plugins"

if [ -n "${BBCHAT_PLUGIN_GIT_URL:-}" ] && [ ! -f "${PLUGIN_DEST}/plugin.yaml" ]; then
    echo "[bbchat-boot] Installing plugin via git: ${BBCHAT_PLUGIN_GIT_URL}"
    git clone --depth 1 "${BBCHAT_PLUGIN_GIT_URL}" "${PLUGIN_DEST}"
else
    mkdir -p "${PLUGIN_DEST}"
    cp /opt/bbchat-plugin-src/plugin.yaml \
       /opt/bbchat-plugin-src/__init__.py \
       /opt/bbchat-plugin-src/adapter.py \
       /opt/bbchat-plugin-src/gateway_env.py \
       /opt/bbchat-plugin-src/richtext.py \
       /opt/bbchat-plugin-src/tools.py \
       "${PLUGIN_DEST}/"
fi

# Sync bundled bbchat-hermes-skill into $HERMES_HOME/skills/
if [ -f /opt/bbchat-plugin-src/skills/bbchat-hermes-skill/SKILL.md ]; then
    mkdir -p "${HERMES_HOME_DIR}/skills/bbchat-hermes-skill"
    cp /opt/bbchat-plugin-src/skills/bbchat-hermes-skill/SKILL.md \
       "${HERMES_HOME_DIR}/skills/bbchat-hermes-skill/SKILL.md"
fi

# Ensure bbchat is enabled in Hermes plugin registry
hermes plugins enable bbchat >/dev/null 2>&1 || true

exec hermes "$@"
