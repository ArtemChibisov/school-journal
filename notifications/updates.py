"""Bookkeeping for Telegram update ids the webhook has already handled."""

from datetime import timedelta

from django.utils import timezone

from .models import TelegramUpdate

# Telegram keeps retrying an unacknowledged update for at most 24 hours; a week leaves margin.
KEEP_UPDATE_IDS_FOR = timedelta(days=7)


def prune_telegram_updates(*, now=None) -> int:
    """Delete update ids older than the retry window; return how many were removed."""
    cutoff = (now or timezone.now()) - KEEP_UPDATE_IDS_FOR
    removed, _ = TelegramUpdate.objects.filter(received_at__lt=cutoff).delete()
    return removed
