"""BotBrain Chat env -> gateway config bridge (``PlatformEntry.env_overrides``)."""

from gateway.config import Platform
from gateway.platform_env import EnvCred, home_step

PLATFORM_BBCHAT = Platform("bbchat")

ENV_ENABLE_CREDENTIALS = ("BBCHAT_TOKEN", "BBCHAT_PROFILE")

ENV_OVERRIDES = (
    EnvCred(
        PLATFORM_BBCHAT,
        ("BBCHAT_TOKEN",),
        token="BBCHAT_TOKEN",
        warn_missing=("BBCHAT_URL", "BBCHAT_TOKEN set but BBCHAT_URL is missing"),
        fixed=(("url", "BBCHAT_URL"),),
    ),
    home_step(PLATFORM_BBCHAT, "BBCHAT_HOME_CHANNEL"),
)

AUTHZ = {
    "allowed_users_env": "BBCHAT_ALLOWED_USERS",
    "allow_all_env": "BBCHAT_ALLOW_ALL_USERS",
    "allow_bots_env": "BBCHAT_ALLOW_BOTS",
    "allowlist_suppresses_pairing": True,
}
