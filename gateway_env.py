"""BotBrain Chat env -> gateway config bridge (``PlatformEntry.env_enablement_fn``).

External user plugins cannot instantiate ``Platform("bbchat")`` at module import
time because the dynamic enum member is created when ``ctx.register_platform``
runs. Instead, credentials and options are seeded lazily through
``env_enablement_fn`` and resolved at adapter construction time.
"""

ENV_ENABLE_CREDENTIALS = ("BBCHAT_TOKEN", "BBCHAT_PROFILE")

AUTHZ = {
    "allowed_users_env": "BBCHAT_ALLOWED_USERS",
    "allow_all_env": "BBCHAT_ALLOW_ALL_USERS",
    "allow_bots_env": "BBCHAT_ALLOW_BOTS",
    "allowlist_suppresses_pairing": True,
}
