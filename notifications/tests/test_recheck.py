from unittest.mock import patch
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from jobs.models import JobLog, JobRun
from jobs.tasks import run_job
from notifications.models import TeacherConfirmation, TeacherContact
from pipeline.models import CriterionEntry


WEBHOOK_SECRET = "test-webhook-secret"


@override_settings(TELEGRAM_WEBHOOK_SECRET=WEBHOOK_SECRET)
class TeacherConfirmationRecheckTests(TestCase):
    def setUp(self):
        self.url = reverse("telegram_webhook")
        self.client = Client(headers={"X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRET})
        # Run the queued recheck at once, through the same run_job the worker uses.
        patcher = patch(
            "notifications.recheck.queue_job", side_effect=lambda job_run: run_job.apply(args=[str(job_run.id)])
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch("notifications.recheck.send_telegram")
    @patch("notifications.recheck.evaluate_criterion_text_with_ai")
    def test_confirmation_triggers_recheck_only_for_confirming_teacher_invalid_entries(self, evaluate_mock, send_telegram_mock):
        evaluate_mock.side_effect = [
            {
                "verdict": "valid",
                "why": "Good now",
                "fix": "",
                "variants": ["Объясняет тему по шагам"],
            },
            {
                "verdict": "invalid",
                "why": "Still vague",
                "fix": "Добавьте измеримое действие",
                "variants": ["Знает тему"],
            },
        ]

        TeacherContact.objects.create(name="Teacher A", chat_id="101", is_active=True)
        TeacherContact.objects.create(name="Teacher B", chat_id="202", is_active=True)
        source_job = JobRun.objects.create(job_type="run_validation")

        a_validated = CriterionEntry.objects.create(
            class_code="4A",
            subject_name="Math",
            teacher_name="Teacher A",
            module_number=1,
            criterion_text="Criterion A1",
            validation_status=CriterionEntry.ValidationStatus.INVALID,
            needs_recheck=True,
            source_sheet_name="Math",
            source_workbook="book.xlsx",
        )
        a_still_invalid = CriterionEntry.objects.create(
            class_code="4A",
            subject_name="Math",
            teacher_name="Teacher A",
            module_number=1,
            criterion_text="Criterion A2",
            validation_status=CriterionEntry.ValidationStatus.INVALID,
            needs_recheck=True,
            source_sheet_name="Math",
            source_workbook="book.xlsx",
        )
        b_entry = CriterionEntry.objects.create(
            class_code="5B",
            subject_name="Science",
            teacher_name="Teacher B",
            module_number=2,
            criterion_text="Criterion B1",
            validation_status=CriterionEntry.ValidationStatus.INVALID,
            needs_recheck=True,
            source_sheet_name="Science",
            source_workbook="book.xlsx",
        )

        response = self.client.post(
            self.url,
            data={
                "message": {
                    "text": f"исправил {source_job.id}",
                    "chat": {"id": 101},
                }
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(response.content, {"ok": True, "status": "confirmed"})

        self.assertEqual(TeacherConfirmation.objects.filter(job_run=source_job).count(), 1)
        recheck_job = JobRun.objects.get(job_type="teacher_criteria_recheck")
        self.assertEqual(recheck_job.status, JobRun.Status.SUCCESS)
        self.assertEqual(recheck_job.params_json["teacher_name"], "Teacher A")

        a_validated.refresh_from_db()
        self.assertEqual(a_validated.validation_status, CriterionEntry.ValidationStatus.VALID)
        self.assertFalse(a_validated.needs_recheck)

        a_still_invalid.refresh_from_db()
        self.assertEqual(a_still_invalid.validation_status, CriterionEntry.ValidationStatus.INVALID)
        self.assertTrue(a_still_invalid.needs_recheck)

        b_entry.refresh_from_db()
        self.assertEqual(b_entry.validation_status, CriterionEntry.ValidationStatus.INVALID)
        self.assertTrue(b_entry.needs_recheck)

        failures = CriterionEntry.objects.filter(
            validation_status=CriterionEntry.ValidationStatus.INVALID,
            needs_recheck=True,
        )
        self.assertEqual(
            list(failures.order_by("criterion_text").values_list("criterion_text", flat=True)),
            ["Criterion A2", "Criterion B1"],
        )
        self.assertEqual(evaluate_mock.call_count, 2)
        send_telegram_mock.assert_called_once()
        self.assertIn("Остались невалидные критерии", send_telegram_mock.call_args.args[1])

        recheck_log = JobLog.objects.get(job_run=source_job, message="Teacher recheck triggered")
        self.assertEqual(recheck_log.context_json["cycle"], 1)

    @patch("notifications.recheck.send_telegram")
    @patch("notifications.recheck.evaluate_criterion_text_with_ai")
    def test_confirmation_sends_final_success_message_when_no_invalid_left(self, evaluate_mock, send_telegram_mock):
        evaluate_mock.return_value = {
            "verdict": "valid",
            "why": "Good now",
            "fix": "",
            "variants": ["Объясняет тему по шагам"],
        }

        TeacherContact.objects.create(name="Teacher A", chat_id="101", is_active=True)
        source_job = JobRun.objects.create(job_type="run_validation")
        CriterionEntry.objects.create(
            class_code="4A",
            subject_name="Math",
            teacher_name="Teacher A",
            module_number=1,
            criterion_text="Criterion A1",
            validation_status=CriterionEntry.ValidationStatus.INVALID,
            needs_recheck=True,
            source_sheet_name="Math",
            source_workbook="book.xlsx",
        )

        response = self.client.post(
            self.url,
            data={
                "message": {
                    "text": f"исправил {source_job.id}",
                    "chat": {"id": 101},
                }
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(response.content, {"ok": True, "status": "confirmed"})
        self.assertEqual(send_telegram_mock.call_count, 1)
        self.assertIn("всё ок", send_telegram_mock.call_args.args[1].lower())

        feedback_log = JobLog.objects.get(job_run=source_job, message="Teacher recheck feedback sent")
        self.assertEqual(feedback_log.context_json["cycle"], 1)
        self.assertEqual(feedback_log.context_json["still_invalid"], 0)

    @override_settings(TEACHER_RECHECK_MAX_CYCLES=1)
    @patch("notifications.views.send_telegram")
    @patch("notifications.recheck.evaluate_criterion_text_with_ai")
    def test_recheck_max_cycles_prevents_infinite_repeats(self, evaluate_mock, send_telegram_mock):
        evaluate_mock.return_value = {
            "verdict": "invalid",
            "why": "Still vague",
            "fix": "Добавьте измеримое действие",
            "variants": ["Знает тему"],
        }

        TeacherContact.objects.create(name="Teacher A", chat_id="101", is_active=True)
        source_job = JobRun.objects.create(job_type="run_validation")
        CriterionEntry.objects.create(
            class_code="4A",
            subject_name="Math",
            teacher_name="Teacher A",
            module_number=1,
            criterion_text="Criterion A1",
            validation_status=CriterionEntry.ValidationStatus.INVALID,
            needs_recheck=True,
            source_sheet_name="Math",
            source_workbook="book.xlsx",
        )

        first = self.client.post(
            self.url,
            data={"message": {"text": f"исправил {source_job.id}", "chat": {"id": 101}}},
            content_type="application/json",
        )
        self.assertJSONEqual(first.content, {"ok": True, "status": "confirmed"})

        second = self.client.post(
            self.url,
            data={"message": {"text": f"исправил {source_job.id}", "chat": {"id": 101}}},
            content_type="application/json",
        )
        self.assertJSONEqual(second.content, {"ok": True, "status": "repeat"})

        self.assertEqual(JobRun.objects.filter(job_type="teacher_criteria_recheck").count(), 1)
        limit_log = JobLog.objects.get(job_run=source_job, message="Teacher recheck skipped: max cycles reached")
        self.assertEqual(limit_log.context_json["cycle"], 2)
        self.assertEqual(limit_log.context_json["max_cycles"], 1)
        self.assertIn("лимит", send_telegram_mock.call_args_list[-1].args[1].lower())


@override_settings(TELEGRAM_WEBHOOK_SECRET=WEBHOOK_SECRET)
class QueuedRecheckTests(TestCase):
    """The webhook answers Telegram at once; OpenAI is asked in the worker."""

    def setUp(self):
        self.url = reverse("telegram_webhook")
        self.client = Client(headers={"X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRET})
        TeacherContact.objects.create(name="Teacher A", chat_id="101", is_active=True)
        self.source_job = JobRun.objects.create(job_type="run_validation")

    def _confirm(self):
        return self.client.post(
            self.url,
            data={"message": {"text": f"исправил {self.source_job.id}", "chat": {"id": 101}}},
            content_type="application/json",
        )

    @patch("notifications.views.send_telegram")
    @patch("notifications.recheck.evaluate_criterion_text_with_ai")
    def test_the_webhook_answers_before_any_recheck_runs(self, evaluate_mock, send_telegram_mock):
        with patch("notifications.recheck.queue_job") as queue_job:
            response = self._confirm()

        self.assertEqual(response.status_code, 200)
        evaluate_mock.assert_not_called()
        send_telegram_mock.assert_not_called()
        recheck = JobRun.objects.get(job_type="teacher_criteria_recheck")
        self.assertEqual(recheck.status, JobRun.Status.PENDING)
        self.assertEqual(recheck.params_json["chat_id"], "101")
        queue_job.assert_called_once_with(recheck)

    @patch("notifications.views.send_telegram")
    def test_a_repeated_update_does_not_queue_a_second_recheck(self, send_telegram_mock):
        with patch("notifications.recheck.queue_job") as queue_job:
            self._confirm()
            self._confirm()

        self.assertEqual(JobRun.objects.filter(job_type="teacher_criteria_recheck").count(), 1)
        queue_job.assert_called_once()
        self.assertTrue(
            JobLog.objects.filter(job_run=self.source_job, message="Teacher recheck already queued").exists()
        )

    def _recheck(self, status, *, created_ago, claimed_ago=None):
        from datetime import timedelta

        from django.utils import timezone

        params = {"source_job_run_id": str(self.source_job.id), "teacher_name": "Teacher A"}
        if claimed_ago is not None:
            params["worker"] = {
                "task_id": "t",
                "hostname": "celery@worker",
                "claimed_at": (timezone.now() - timedelta(minutes=claimed_ago)).isoformat(),
            }
        return JobRun.objects.create(
            job_type="teacher_criteria_recheck",
            status=status,
            started_at=timezone.now() - timedelta(minutes=created_ago),
            params_json=params,
        )

    @patch("notifications.views.send_telegram")
    def test_a_recheck_running_for_long_does_not_block_the_next_one(self, send_telegram_mock):
        stuck = self._recheck(JobRun.Status.RUNNING, created_ago=120, claimed_ago=120)

        with patch("notifications.recheck.queue_job") as queue_job:
            self._confirm()

        stuck.refresh_from_db()
        self.assertEqual(stuck.status, JobRun.Status.FAILED)
        queue_job.assert_called_once()

    @patch("notifications.views.send_telegram")
    def test_a_recheck_still_waiting_in_the_queue_is_not_replaced(self, send_telegram_mock):
        """Behind a long mailing it can wait for hours; replacing it would burn a cycle for nothing."""

        waiting = self._recheck(JobRun.Status.PENDING, created_ago=120)

        with patch("notifications.recheck.queue_job") as queue_job:
            self._confirm()

        waiting.refresh_from_db()
        self.assertEqual(waiting.status, JobRun.Status.PENDING)
        queue_job.assert_not_called()

    @patch("notifications.views.send_telegram")
    def test_a_recheck_that_just_started_after_a_long_wait_is_not_replaced(self, send_telegram_mock):
        working = self._recheck(JobRun.Status.RUNNING, created_ago=120, claimed_ago=2)

        with patch("notifications.recheck.queue_job") as queue_job:
            self._confirm()

        working.refresh_from_db()
        self.assertEqual(working.status, JobRun.Status.RUNNING)
        queue_job.assert_not_called()
