from unittest.mock import patch
from uuid import uuid4
from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse

from jobs.models import JobRun
from journal_links.models import ClassSheetLink, DescriptorCriteriaReportTarget


class JournalLinkViewsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="u", password="p")
        self.user.user_permissions.add(Permission.objects.get(codename="run_validation"))
        self.user.user_permissions.add(Permission.objects.get(codename="run_check_missing_data"))
        self.user.user_permissions.add(Permission.objects.get(codename="view_classsheetlink"))
        self.client.force_login(self.user)
        self.link = ClassSheetLink.objects.create(
            class_code="7B",
            subject_name="Science",
            teacher_name="Teacher",
            google_sheet_url="https://docs.google.com/spreadsheets/d/abc123/edit#gid=0",
            is_active=True,
        )

    def test_run_link_validation_redirects_to_job_run_detail(self):
        fake_job = JobRun(id=uuid4())
        with patch("journal_links.views.enqueue_validation_job", return_value=fake_job) as mocked:
            response = self.client.post(reverse("journal_links:run_link_validation", args=[self.link.id]))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("job_run_detail", kwargs={"run_id": fake_job.id}))
        mocked.assert_called_once_with(link_id=self.link.id, initiated_by=self.user)

    def test_list_shows_missing_data_check_button_with_permission(self):
        response = self.client.get(reverse("journal_links:list_links"))
        self.assertContains(response, "Проверить незаполненные (лог-чат)")

    def test_list_is_class_to_google_sheet_mapping(self):
        response = self.client.get(reverse("journal_links:list_links"))

        self.assertContains(response, "7B")
        self.assertContains(response, "Google Sheet")
        self.assertNotContains(response, "Science")
        self.assertNotContains(response, "Teacher")

    def test_list_orders_links_by_id_ascending(self):
        second_link = ClassSheetLink.objects.create(
            class_code="1A",
            subject_name="Math",
            teacher_name="Another Teacher",
            google_sheet_url="https://docs.google.com/spreadsheets/d/def456/edit#gid=0",
            is_active=True,
        )

        response = self.client.get(reverse("journal_links:list_links"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual([link.id for link in response.context["links"]], [self.link.id, second_link.id])

    def test_report_target_requires_change_permission(self):
        response = self.client.get(reverse("journal_links:descriptor_criteria_report_target"))

        self.assertEqual(response.status_code, 403)

    def test_report_target_form_saves_active_target(self):
        self.user.user_permissions.add(Permission.objects.get(codename="change_classsheetlink"))

        response = self.client.post(
            reverse("journal_links:descriptor_criteria_report_target"),
            {
                "name": "Descriptor report",
                "google_sheet_url": "https://docs.google.com/spreadsheets/d/report123/edit",
                "is_active": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        target = DescriptorCriteriaReportTarget.objects.get()
        self.assertEqual(target.name, "Descriptor report")
        self.assertTrue(target.is_active)
