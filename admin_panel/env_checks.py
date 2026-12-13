"""Checks on environment settings that must stop the app from starting when they fail.

Kept free of Django imports so `settings.py` can call them and tests can call them directly.
"""

from __future__ import annotations

import re

# Telegram accepts 1-256 characters from this set for setWebhook's secret_token.
_TELEGRAM_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


def telegram_webhook_config_problem(*, debug: bool, bot_token: str, secret: str) -> str | None:
    """What is wrong with the Telegram webhook settings, or None when they are usable.

    A production bot without a secret would accept webhook calls from anyone, so that is a
    problem. In DEBUG, or without a bot token, the webhook simply refuses every call (see
    `notifications.views.telegram_webhook`), which is safe.
    """

    if secret and not _TELEGRAM_SECRET_RE.match(secret):
        return (
            "TELEGRAM_WEBHOOK_SECRET may contain only A-Z, a-z, 0-9, _ and - "
            "(1-256 characters), as Telegram's setWebhook requires."
        )
    if not debug and bot_token and not secret:
        return (
            "TELEGRAM_WEBHOOK_SECRET is required when TELEGRAM_BOT_TOKEN is set and DEBUG is off: "
            "without it anyone can call the Telegram webhook."
        )
    return None
