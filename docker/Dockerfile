# Common base image for Hermes Agent instances running the native BotBrain Chat plugin.
# Multiple named agents (e.g. hermes-ada, hermes-alan) run from this single shared image
# with isolated persistent /opt/data directories (SOUL.md, config.yaml, .env, sessions).
FROM nousresearch/hermes-agent:latest

LABEL org.opencontainers.image.title="bbchat-hermes-base" \
      org.opencontainers.image.description="Hermes Agent with native BotBrain Chat platform plugin pre-staged" \
      org.opencontainers.image.source="https://github.com/FredLackeySandbox/bbchat-hermes-plugin"

USER root

# Stage the bbchat plugin source inside the common base image so every instance
# launched from this image can install/sync it cleanly into $HERMES_HOME/plugins/bbchat
# without duplicating builds or requiring runtime git credentials.
COPY plugin.yaml __init__.py adapter.py gateway_env.py richtext.py tools.py install.sh /opt/bbchat-plugin-src/
COPY skills/ /opt/bbchat-plugin-src/skills/
RUN chmod +x /opt/bbchat-plugin-src/install.sh

# Ensure the bbchat plugin is also installed cleanly into /opt/data/plugins/bbchat on container boot
# while preserving Hermes's standard /init + main-wrapper.sh entrypoint.
COPY docker/boot-with-bbchat.sh /usr/local/bin/boot-with-bbchat.sh
RUN chmod +x /usr/local/bin/boot-with-bbchat.sh

CMD ["/usr/local/bin/boot-with-bbchat.sh", "gateway", "run"]
