from datetime import timedelta
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from notifications.models import TeacherContact, TelegramUpdate
from notifications.updates import prune_telegram_updates

SECRET = "test-webhook-secret"
HEADERS = {"X-Telegram-Bot-Api-Secret-Token": SECRET}


def _update(text: str, chat_id: int, update_id: int | None) -> dict:
    payload = {"message": {"text": text, "chat": {"id": chat_id}}}
    if update_id is not None:
        payload["update_id"] = update_id
    return payload


@override_settings(TELEGRAM_WEBHOOK_SECRET=SECRET)
class WebhookUpdateDedupTests(TestCase):
    """Telegram delivers at least once: a redelivered update_id must be handled only once."""

    def setUp(self):
        self.url = reverse("telegram_webhook")
        self.contact = TeacherContact.objects.create(
            name="Teacher A", registration_token="tok123", is_active=False, chat_id=""
        )

    def _post(self, data):
        return Client(headers=HEADERS).post(self.url, data=data, content_type="application/json")

    @patch("notifications.views.send_telegram")
    def test_redelivered_update_is_acknowledged_and_not_handled_again(self, send_mock):
        first = self._post(_update("/start register_tok123", 111, update_id=500))
        second = self._post(_update("/start register_tok123", 111, update_id=500))

        self.assertEqual(first.json()["status"], "registered")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "duplicate")
        # Without the check the second delivery answers "link is invalid" to a teacher who just
        # registered successfully.
        send_mock.assert_called_once()

    @patch("notifications.views.send_telegram")
    def test_different_updates_are_each_handled(self, send_mock):
        self._post(_update("/start register_tok123", 111, update_id=500))
        response = self._post(_update("/start", 111, update_id=501))

        self.assertNotEqual(response.json()["status"], "duplicate")
        self.assertEqual(send_mock.call_count, 2)

    @patch("notifications.views.send_telegram")
    def test_update_whose_handling_failed_is_handled_on_redelivery(self, send_mock):
        send_mock.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            self._post(_update("/start register_tok123", 111, update_id=500))
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.chat_id, "")
        self.assertFalse(TelegramUpdate.objects.filter(update_id=500).exists())

        send_mock.side_effect = None
        response = self._post(_update("/start register_tok123", 111, update_id=500))

        self.assertEqual(response.json()["status"], "registered")

    @patch("notifications.views.send_telegram")
    def test_update_without_an_id_is_still_handled(self, send_mock):
        response = self._post(_update("/start register_tok123", 111, update_id=None))

        self.assertEqual(response.json()["status"], "registered")
        self.assertFalse(TelegramUpdate.objects.exists())


class PruneTelegramUpdatesTests(TestCase):
    def test_old_update_ids_are_removed_and_recent_ones_kept(self):
        now = timezone.now()
        old = TelegramUpdate.objects.create(update_id=1)
        recent = TelegramUpdate.objects.create(update_id=2)
        TelegramUpdate.objects.filter(pk=old.pk).update(received_at=now - timedelta(days=8))
        TelegramUpdate.objects.filter(pk=recent.pk).update(received_at=now - timedelta(days=1))

        removed = prune_telegram_updates(now=now)

        self.assertEqual(removed, 1)
        self.assertEqual(list(TelegramUpdate.objects.values_list("update_id", flat=True)), [2])
