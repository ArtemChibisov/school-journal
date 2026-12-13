from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from jobs.models import JobRun
from notifications.models import TeacherConfirmation, TeacherContact

SECRET = "test-webhook-secret"
HEADER = "X-Telegram-Bot-Api-Secret-Token"


def _update(text: str, chat_id: int) -> dict:
    return {"message": {"text": text, "chat": {"id": chat_id}}}


@override_settings(TELEGRAM_WEBHOOK_SECRET=SECRET)
class WebhookSecretTests(TestCase):
    """Only Telegram, which knows the secret set with setWebhook, may call the webhook."""

    def setUp(self):
        self.url = reverse("telegram_webhook")
        self.contact = TeacherContact.objects.create(
            name="Teacher A", registration_token="tok123", is_active=False, chat_id=""
        )

    def _post(self, data, headers=None):
        return Client(headers=headers or {}).post(self.url, data=data, content_type="application/json")

    @patch("notifications.views.send_telegram")
    def test_request_without_secret_is_refused_and_changes_nothing(self, send_mock):
        response = self._post(_update("/start register_tok123", 111))

        self.assertEqual(response.status_code, 403)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.chat_id, "")
        self.assertEqual(self.contact.registration_token, "tok123")
        send_mock.assert_not_called()

    @patch("notifications.views.send_telegram")
    def test_request_with_wrong_secret_is_refused(self, send_mock):
        response = self._post(_update("/start register_tok123", 111), headers={HEADER: "guess"})

        self.assertEqual(response.status_code, 403)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.chat_id, "")
        send_mock.assert_not_called()

    def test_forged_confirmation_for_a_linked_teacher_is_refused(self):
        TeacherContact.objects.create(name="Teacher B", chat_id="222", is_active=True)
        job_run = JobRun.objects.create(job_type="run_validation")

        response = self._post(_update(f"готово {job_run.id}", 222))

        self.assertEqual(response.status_code, 403)
        self.assertFalse(TeacherConfirmation.objects.exists())

    @patch("notifications.views.send_telegram")
    def test_request_with_the_secret_is_processed(self, send_mock):
        response = self._post(_update("/start register_tok123", 111), headers={HEADER: SECRET})

        self.assertEqual(response.status_code, 200)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.chat_id, "111")
        self.assertIsNone(self.contact.registration_token)

    @override_settings(TELEGRAM_WEBHOOK_SECRET="")
    def test_without_a_configured_secret_every_request_is_refused(self):
        response = self._post(_update("/start register_tok123", 111), headers={HEADER: ""})

        self.assertEqual(response.status_code, 403)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.chat_id, "")


@override_settings(TELEGRAM_WEBHOOK_SECRET=SECRET)
class BindOnlyThroughPersonalLinkTests(TestCase):
    """A chat is bound to a teacher only by the teacher's personal registration link."""

    def setUp(self):
        self.url = reverse("telegram_webhook")
        self.client = Client(headers={HEADER: SECRET})

    @patch("notifications.views.send_telegram")
    def test_typing_an_unlinked_teachers_name_does_not_bind_the_chat(self, send_mock):
        contact = TeacherContact.objects.create(
            name="Иван Иванов", registration_token="tok456", is_active=False, chat_id=""
        )

        response = self.client.post(self.url, data=_update("Иван Иванов", 333), content_type="application/json")

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(response.content, {"ok": True, "status": "registration_link_required"})
        contact.refresh_from_db()
        self.assertEqual(contact.chat_id, "")
        self.assertFalse(contact.is_active)
        self.assertEqual(contact.registration_token, "tok456")
        send_mock.assert_called_once()
        self.assertIn("персональной ссылке", send_mock.call_args.args[1])

    @patch("notifications.views.send_telegram")
    def test_start_without_a_token_asks_for_the_personal_link_not_a_name(self, send_mock):
        response = self.client.post(self.url, data=_update("/start", 444), content_type="application/json")

        self.assertJSONEqual(response.content, {"ok": True, "status": "registration_link_required"})
        reply = send_mock.call_args.args[1]
        self.assertIn("персональной ссылке", reply)
        self.assertNotIn("имя и фамилию", reply)
