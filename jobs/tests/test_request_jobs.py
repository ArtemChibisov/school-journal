"""Long Google and OpenAI work is queued; the request only creates the run and redirects."""

from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse

from jobs.models import JobRun
from jobs.tasks import run_job
from journal_links.models import ClassSheetLink


def _no_google(*args, **kwargs):
    raise AssertionError("the request read a journal from Google")


class RequestJobTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="admin", password="p")
        self.user.user_permissions.add(
            *Permission.objects.filter(codename__in=["run_check_missing_data", "run_validation", "view_jobrun"])
        )
        self.client.force_login(self.user)
        self.link = ClassSheetLink.objects.create(
            class_code="4A",
            subject_name="",
            google_sheet_url="https://docs.google.com/spreadsheets/d/sheet4aaaaaaaaaaaaaaa/edit",
            is_active=True,
        )

    def _post(self, url, data=None):
        with patch("validation.job_runner.fetch_workbook_for_link", side_effect=_no_google), patch(
            "validation.grade_value_check.fetch_workbook_for_link", side_effect=_no_google
        ), patch.object(run_job, "delay") as delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(url, data or {})
        run = JobRun.objects.get()
        delay.assert_called_once_with(str(run.id))
        self.assertEqual(run.status, JobRun.Status.PENDING)
        return response, run

    def test_missing_data_check_from_the_runs_page_is_queued(self):
        response, run = self._post(reverse("run_missing_data_check"))

        self.assertEqual(run.job_type, "check_missing_data")
        self.assertRedirects(response, reverse("job_run_detail", args=[run.id]), fetch_redirect_response=False)

    def test_missing_data_check_from_the_links_page_is_queued(self):
        response, run = self._post(reverse("journal_links:run_missing_data_check"))

        self.assertEqual(run.job_type, "check_missing_data")
        self.assertRedirects(response, reverse("job_run_detail", args=[run.id]), fetch_redirect_response=False)

    def test_link_validation_is_queued(self):
        response, run = self._post(reverse("journal_links:run_link_validation", args=[self.link.id]))

        self.assertEqual(run.job_type, "validation")
        self.assertEqual(run.params_json["link_id"], self.link.id)
        self.assertRedirects(response, reverse("job_run_detail", args=[run.id]), fetch_redirect_response=False)

    def test_grade_value_check_is_queued(self):
        response, run = self._post(reverse("journal_links:run_grade_value_check"), {"class_code": "4A"})

        self.assertEqual(run.job_type, "grade_value_check")
        self.assertEqual(run.params_json["class_code"], "4A")
        self.assertRedirects(response, reverse("journal_links:grade_value_report"), fetch_redirect_response=False)

    def test_the_grade_page_says_the_check_is_still_running(self):
        JobRun.objects.create(job_type="grade_value_check", status=JobRun.Status.PENDING)

        response = self.client.get(reverse("journal_links:grade_value_report"))

        self.assertContains(response, "Проверка выполняется")
        self.assertContains(response, 'http-equiv="refresh"')

    def test_a_check_that_never_ran_is_not_shown_as_clean(self):
        JobRun.objects.create(
            job_type="grade_value_check",
            status=JobRun.Status.FAILED,
            result_json={"error": {"type": "QueueUnavailable", "message": "queue unavailable: refused"}},
        )

        response = self.client.get(reverse("journal_links:grade_value_report"))

        self.assertContains(response, "queue unavailable")
        self.assertNotContains(response, "Все оценки читаются")

    def test_a_failed_check_without_an_error_text_still_renders(self):
        """Every journal failed to download: FAILED with counts, but no `error` key."""

        JobRun.objects.create(
            job_type="grade_value_check",
            status=JobRun.Status.FAILED,
            result_json={"classes_checked": 0, "classes_failed": 3, "problems": []},
        )

        response = self.client.get(reverse("journal_links:grade_value_report"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "причина в технических логах")

    def test_a_partly_failed_check_does_not_say_every_grade_is_readable(self):
        JobRun.objects.create(
            job_type="grade_value_check",
            status=JobRun.Status.PARTIAL,
            result_json={"classes_checked": 2, "classes_failed": 1, "problems": [], "problems_total": 0},
        )

        response = self.client.get(reverse("journal_links:grade_value_report"))

        self.assertNotContains(response, "Все оценки читаются")
        self.assertContains(response, "проверить не удалось")
