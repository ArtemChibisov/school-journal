import json
from io import StringIO
from unittest.mock import MagicMock, patch
from urllib import parse

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from admin_panel.env_checks import telegram_webhook_config_problem

CONFIGURED = {
    "TELEGRAM_BOT_TOKEN": "123:abc",
    "TELEGRAM_WEBHOOK_URL": "https://example.test/telegram/webhook/",
    "TELEGRAM_WEBHOOK_SECRET": "s3cret_value-1",
}


def _telegram_response(body: dict) -> MagicMock:
    response = MagicMock()
    response.read.return_value = json.dumps(body).encode("utf-8")
    response.__enter__.return_value = response
    return response


@override_settings(**CONFIGURED)
class SetTelegramWebhookCommandTests(SimpleTestCase):
    @patch("notifications.services.request.urlopen")
    def test_registers_the_url_with_the_secret(self, urlopen_mock):
        urlopen_mock.return_value = _telegram_response({"ok": True, "result": True})
        out = StringIO()

        call_command("set_telegram_webhook", stdout=out)

        sent = urlopen_mock.call_args.args[0]
        self.assertEqual(sent.full_url, "https://api.telegram.org/bot123:abc/setWebhook")
        params = parse.parse_qs(sent.data.decode("utf-8"))
        self.assertEqual(params["url"], ["https://example.test/telegram/webhook/"])
        self.assertEqual(params["secret_token"], ["s3cret_value-1"])
        self.assertIn("https://example.test/telegram/webhook/", out.getvalue())
        self.assertNotIn("s3cret_value-1", out.getvalue())

    @patch("notifications.services.request.urlopen")
    def test_telegram_refusal_is_an_error(self, urlopen_mock):
        urlopen_mock.return_value = _telegram_response({"ok": False, "description": "bad webhook"})

        with self.assertRaisesMessage(CommandError, "bad webhook"):
            call_command("set_telegram_webhook", stdout=StringIO())

    @override_settings(TELEGRAM_WEBHOOK_SECRET="")
    @patch("notifications.services.request.urlopen")
    def test_missing_secret_is_an_error_and_nothing_is_sent(self, urlopen_mock):
        with self.assertRaisesMessage(CommandError, "TELEGRAM_WEBHOOK_SECRET"):
            call_command("set_telegram_webhook", stdout=StringIO())
        urlopen_mock.assert_not_called()

    @override_settings(TELEGRAM_WEBHOOK_URL="")
    @patch("notifications.services.request.urlopen")
    def test_missing_url_is_an_error_and_nothing_is_sent(self, urlopen_mock):
        with self.assertRaisesMessage(CommandError, "TELEGRAM_WEBHOOK_URL"):
            call_command("set_telegram_webhook", stdout=StringIO())
        urlopen_mock.assert_not_called()


class TelegramWebhookConfigProblemTests(SimpleTestCase):
    """Production must not start a bot whose webhook would refuse every call."""

    def test_production_bot_without_secret_is_a_problem(self):
        problem = telegram_webhook_config_problem(debug=False, bot_token="123:abc", secret="")
        self.assertIn("TELEGRAM_WEBHOOK_SECRET", problem)

    def test_production_bot_with_secret_is_fine(self):
        self.assertIsNone(telegram_webhook_config_problem(debug=False, bot_token="123:abc", secret="ok_Secret-1"))

    def test_no_bot_needs_no_secret(self):
        self.assertIsNone(telegram_webhook_config_problem(debug=False, bot_token="", secret=""))

    def test_debug_needs_no_secret(self):
        self.assertIsNone(telegram_webhook_config_problem(debug=True, bot_token="123:abc", secret=""))

    def test_secret_with_characters_telegram_rejects_is_a_problem(self):
        problem = telegram_webhook_config_problem(debug=False, bot_token="123:abc", secret="has space!")
        self.assertIn("A-Z, a-z, 0-9, _ and -", problem)
