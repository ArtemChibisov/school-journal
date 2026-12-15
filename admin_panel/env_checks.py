"""Checks on environment settings that must stop the app from starting when they fail.

Kept free of Django imports so `settings.py` can call them and tests can call them directly.
"""

from __future__ import annotations

import re

# Telegram accepts 1-256 characters from this set for setWebhook's secret_token.
_TELEGRAM_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


def telegram_webhook_config_problem(*, debug: bool, bot_token: str, secret: str) -> str | None:
    """What is wrong with the Telegram webhook settings, or None when they are usable.

    Without a secret the webhook refuses every call (see `notifications.views.telegram_webhook`),
    so a production bot would silently receive nothing: teachers could neither register nor
    confirm. That is caught at startup. In DEBUG, or without a bot token, it is allowed.
    """

    if secret and not _TELEGRAM_SECRET_RE.match(secret):
        return (
            "TELEGRAM_WEBHOOK_SECRET may contain only A-Z, a-z, 0-9, _ and - "
            "(1-256 characters), as Telegram's setWebhook requires."
        )
    if not debug and bot_token and not secret:
        return (
            "TELEGRAM_WEBHOOK_SECRET is required when TELEGRAM_BOT_TOKEN is set and DEBUG is off: "
            "without it the webhook refuses every call and the bot receives nothing."
        )
    return None


def parse_env_flag(value: str | None, *, default: bool) -> bool:
    """An on/off environment value. Unset or empty means the default.

    `.env.example` lists optional flags with an empty value; read as "off", such a line would
    silently override a default that depends on other settings.
    """

    if value is None or not value.strip():
        return default
    return value.strip().strip('"').strip("'").lower() in {"1", "true", "yes", "on"}


DEV_SECRET_KEY = "dev-insecure-key-change-me"
# Placeholders that ship in the repository: a server using one signs sessions and CSRF tokens
# with a key anybody can read.
_PLACEHOLDER_SECRET_KEYS = {DEV_SECRET_KEY, "change-me"}


def secret_key_problem(*, debug: bool, secret_key: str) -> str | None:
    """What is wrong with DJANGO_SECRET_KEY, or None. Only DEBUG may run on the dev key."""

    if debug:
        return None
    if not secret_key.strip() or secret_key.strip() in _PLACEHOLDER_SECRET_KEYS:
        return (
            "DJANGO_SECRET_KEY must be set to a secret value when DEBUG is off; the repository's "
            "placeholder would let anyone forge sessions."
        )
    return None
