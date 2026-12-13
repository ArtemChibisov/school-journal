from django.db import IntegrityError, transaction
from django.test import TestCase

from jobs.models import JobRun
from notifications.models import NotificationEvent, TeacherContact


class TeacherContactCompatibilityTests(TestCase):
    def test_teacher_name_alias_returns_name(self):
        contact = TeacherContact.objects.create(name="Иван Иванов")

        self.assertEqual(contact.teacher_name, "Иван Иванов")

    def test_last_seen_at_compatibility_property_exists(self):
        contact = TeacherContact.objects.create(name="Мария Петрова")

        self.assertIsNone(contact.last_seen_at)


class NotificationEventClaimTests(TestCase):
    """Only one pending email claim per letter; everything else may repeat a hash."""

    def setUp(self):
        self.job_run = JobRun.objects.create(job_type="parent_reports_send")

    def _event(self, channel, status):
        return NotificationEvent.objects.create(
            job_run=self.job_run, teacher_name="x", channel=channel, status=status, payload_hash="h"
        )

    def test_a_second_pending_email_claim_for_the_same_letter_is_refused(self):
        self._event(NotificationEvent.Channel.EMAIL, NotificationEvent.Status.PENDING)

        with self.assertRaises(IntegrityError), transaction.atomic():
            self._event(NotificationEvent.Channel.EMAIL, NotificationEvent.Status.PENDING)

    def test_other_events_may_repeat_a_hash(self):
        for channel, status in (
            (NotificationEvent.Channel.EMAIL, NotificationEvent.Status.SENT),
            (NotificationEvent.Channel.EMAIL, NotificationEvent.Status.SENT),
            (NotificationEvent.Channel.EMAIL, NotificationEvent.Status.PENDING),
            (NotificationEvent.Channel.TELEGRAM, NotificationEvent.Status.SENT),
            (NotificationEvent.Channel.TELEGRAM, NotificationEvent.Status.SENT),
        ):
            self._event(channel, status)

        self.assertEqual(NotificationEvent.objects.count(), 5)
