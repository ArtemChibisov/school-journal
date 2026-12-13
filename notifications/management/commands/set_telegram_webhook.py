from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from notifications.services import TelegramSendError, set_telegram_webhook


class Command(BaseCommand):
    help = (
        "Register TELEGRAM_WEBHOOK_URL as the bot's webhook with TELEGRAM_WEBHOOK_SECRET, "
        "so the app accepts only calls that come from Telegram."
    )

    def handle(self, *args, **options):
        url = getattr(settings, "TELEGRAM_WEBHOOK_URL", "")
        secret = getattr(settings, "TELEGRAM_WEBHOOK_SECRET", "")
        if not url:
            raise CommandError("Set TELEGRAM_WEBHOOK_URL, e.g. https://<host>/telegram/webhook/")
        if not secret:
            raise CommandError("Set TELEGRAM_WEBHOOK_SECRET: A-Z, a-z, 0-9, _ and -, up to 256 characters")

        try:
            set_telegram_webhook(url=url, secret=secret)
        except TelegramSendError as exc:
            raise CommandError(f"Telegram refused the webhook: {exc}") from exc

        self.stdout.write(self.style.SUCCESS(f"Webhook registered: {url} (with secret token)"))
