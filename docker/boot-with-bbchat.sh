#!/bin/sh
# Boot wrapper inside the common bbchat-hermes-base image.
# Ensures the bbchat plugin is installed in $HERMES_HOME/plugins/bbchat
# (either from the staged repo or via GitHub if BBCHAT_PLUGIN_GIT_URL is set)
# before exec'ing `hermes "$@"`.
set -eu

HERMES_HOME_DIR="${HERMES_HOME:-/opt/data}"
PLUGIN_DEST="${HERMES_HOME_DIR}/plugins/bbchat"

mkdir -p "${HERMES_HOME_DIR}/plugins"

if [ ! -f "${PLUGIN_DEST}/plugin.yaml" ]; then
    if [ -n "${BBCHAT_PLUGIN_GIT_URL:-}" ]; then
        echo "[bbchat-boot] Installing plugin via git: ${BBCHAT_PLUGIN_GIT_URL}"
        git clone --depth 1 "${BBCHAT_PLUGIN_GIT_URL}" "${PLUGIN_DEST}"
    else
        echo "[bbchat-boot] Installing plugin from common base image into ${PLUGIN_DEST}"
        mkdir -p "${PLUGIN_DEST}"
        cp /opt/bbchat-plugin-src/plugin.yaml \
           /opt/bbchat-plugin-src/__init__.py \
           /opt/bbchat-plugin-src/adapter.py \
           /opt/bbchat-plugin-src/gateway_env.py \
           /opt/bbchat-plugin-src/richtext.py \
           /opt/bbchat-plugin-src/tools.py \
           "${PLUGIN_DEST}/"
    fi
fi

exec hermes "$@"
