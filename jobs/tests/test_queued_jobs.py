"""Every long job is queued for the worker, and runs and fails through `jobs.tasks.run_job`."""

import importlib
import threading
from datetime import date
from unittest.mock import patch

from django.test import TestCase

from jobs import tasks
from jobs.models import JobRun
from jobs.tasks import run_job
from journal_links.models import ClassSheetLink
from pipeline import ai_criteria_review, module_pdf_reports, module_pdf_scan, module_review_reports
from pipeline import student_review_reports
from school_years.models import SchoolModule, SchoolYear
from validation import descriptor_criteria_fill, grade_value_check, job_runner


def _no_threads(*args, **kwargs):
    raise AssertionError("a job started a thread in the web process")


class QueuedJobTests(TestCase):
    def setUp(self):
        year = SchoolYear.objects.create(name="26/27", is_active=True)
        self.module = SchoolModule.objects.create(
            school_year=year,
            number=SchoolModule.Number.MODULE_1,
            starts_on=date(2026, 9, 1),
            ends_on=date(2026, 10, 2),
        )
        self.link = ClassSheetLink.objects.create(
            class_code="4A",
            subject_name="",
            google_sheet_url="https://docs.google.com/spreadsheets/d/sheet4aaaaaaaaaaaaaaa/edit",
            is_active=True,
        )

    def _enqueues(self):
        """(name, runner to patch, how to enqueue) for every queued job."""

        return [
            (
                "module review reports",
                "pipeline.module_review_reports.run_module_review_reports_job",
                lambda: module_review_reports.enqueue_module_review_reports_job(module_id=self.module.pk),
            ),
            (
                "module pdf reports",
                "pipeline.module_pdf_reports.run_module_pdf_reports_job",
                lambda: module_pdf_reports.enqueue_module_pdf_reports_job(module_id=self.module.pk),
            ),
            (
                "module pdf scan",
                "pipeline.module_pdf_scan.run_module_pdf_scan_job",
                lambda: module_pdf_scan.enqueue_module_pdf_scan_job(module_id=self.module.pk),
            ),
            (
                "student review reports",
                "pipeline.student_review_reports.run_prepare_student_review_reports_job",
                lambda: student_review_reports.enqueue_prepare_student_review_reports_job(
                    class_sheet_link_id=self.link.id,
                    drive_folder_url="https://drive.google.com/drive/folders/folder123456789",
                    module_number=1,
                    module_dates="",
                ),
            ),
            (
                "ai criteria review",
                "pipeline.ai_criteria_review.run_ai_criteria_class_review_job",
                lambda: ai_criteria_review.enqueue_ai_criteria_class_review_job(class_code="4A", all_active=False),
            ),
            (
                "link validation",
                "validation.job_runner.run_validation_job",
                lambda: job_runner.enqueue_validation_job(link_id=self.link.id),
            ),
            (
                "missing data check",
                "validation.job_runner.run_check_missing_data_job",
                lambda: job_runner.enqueue_check_missing_data_job(all_active=True),
            ),
            (
                "grade value check",
                "validation.grade_value_check.run_grade_value_check",
                lambda: grade_value_check.enqueue_grade_value_check(class_code="4A"),
            ),
            (
                "descriptor criteria fill check",
                "validation.descriptor_criteria_fill.run_descriptor_criteria_fill_check_job",
                lambda: descriptor_criteria_fill.enqueue_descriptor_criteria_fill_check_job(
                    class_code="4A", all_active=False
                ),
            ),
        ]

    def _queue(self, enqueue):
        with patch.object(threading, "Thread", side_effect=_no_threads), patch.object(run_job, "delay") as delay:
            with self.captureOnCommitCallbacks(execute=True):
                job_run = enqueue()
        delay.assert_called_once_with(str(job_run.id))
        return job_run

    def test_every_job_is_queued_not_run_in_a_thread(self):
        for name, _, enqueue in self._enqueues():
            with self.subTest(job=name):
                job_run = self._queue(enqueue)
                self.assertEqual(job_run.status, JobRun.Status.PENDING)
                self.assertIn(job_run.job_type, tasks.REGISTRY)

    def test_every_job_runs_its_runner_through_run_job(self):
        for name, runner, enqueue in self._enqueues():
            with self.subTest(job=name):
                job_run = self._queue(enqueue)

                def succeed(**kwargs):
                    run = kwargs["job_run"]
                    run.status = JobRun.Status.SUCCESS
                    run.save(update_fields=["status"])
                    return run

                with patch(runner, side_effect=succeed) as called:
                    run_job.apply(args=[str(job_run.id)])

                called.assert_called_once()
                job_run.refresh_from_db()
                self.assertEqual(job_run.status, JobRun.Status.SUCCESS)

    def test_every_job_fails_its_run_when_the_runner_raises(self):
        for name, runner, enqueue in self._enqueues():
            with self.subTest(job=name):
                job_run = self._queue(enqueue)

                with patch(runner, side_effect=RuntimeError("Drive said no")):
                    run_job.apply(args=[str(job_run.id)])

                job_run.refresh_from_db()
                self.assertEqual(job_run.status, JobRun.Status.FAILED)
                self.assertIn("Drive said no", str(job_run.result_json))

    def test_module_jobs_keep_an_empty_class_list_meaning_every_class(self):
        job_run = self._queue(
            lambda: module_review_reports.enqueue_module_review_reports_job(module_id=self.module.pk, class_codes=[])
        )

        with patch("pipeline.module_review_reports.run_module_review_reports_job") as called:
            run_job.apply(args=[str(job_run.id)])

        self.assertIsNone(called.call_args.kwargs["class_codes"])

    def test_every_registered_adapter_can_be_imported(self):
        for job_type, path in tasks.REGISTRY.items():
            with self.subTest(job_type=job_type):
                module_name, _, name = path.partition(":")
                self.assertTrue(callable(getattr(importlib.import_module(module_name), name)))

    def test_every_runner_given_a_claimed_run_keeps_the_worker_marker(self):
        """The marker is how a restarted worker finds what it was doing; a runner must not drop it.

        Each of these runners rewrites the run's params when it starts.
        """

        from contextlib import ExitStack

        from notifications.models import TeacherContact
        from notifications.recheck import enqueue_teacher_recheck_job

        contact = TeacherContact.objects.create(name="Teacher A", chat_id="101", is_active=True)
        source = JobRun.objects.create(job_type="run_validation")
        no_google = {"side_effect": RuntimeError("no Google in tests")}
        cases = [
            (
                "fill check",
                lambda: descriptor_criteria_fill.enqueue_descriptor_criteria_fill_check_job(class_code="ZZ", all_active=False),
                {"validation.descriptor_criteria_fill._update_report_status": {}},
            ),
            (
                "ai review",
                lambda: ai_criteria_review.enqueue_ai_criteria_class_review_job(class_code="ZZ", all_active=False),
                {"pipeline.ai_criteria_review._update_ai_report_status": {}},
            ),
            (
                "student reports",
                lambda: student_review_reports.enqueue_prepare_student_review_reports_job(
                    class_sheet_link_id=self.link.id,
                    drive_folder_url="https://drive.google.com/drive/folders/folder123456789",
                    module_number=1,
                    module_dates="",
                ),
                {
                    "pipeline.student_review_reports.fetch_workbook_for_link": no_google,
                    "pipeline.student_review_reports.upload_docx_files_to_drive_folder": {},
                },
            ),
            (
                "validation",
                lambda: job_runner.enqueue_validation_job(class_code="ZZ"),
                {"validation.job_runner.fetch_workbook_for_link": no_google},
            ),
            (
                "grade check",
                lambda: grade_value_check.enqueue_grade_value_check(class_code="ZZ"),
                {"validation.grade_value_check.fetch_workbook_for_link": no_google},
            ),
            (
                "teacher recheck",
                lambda: enqueue_teacher_recheck_job(source_job_run=source, contact=contact, cycle=1)[0],
                {"notifications.recheck.send_telegram": {}},
            ),
        ]
        for name, enqueue, patches in cases:
            with self.subTest(job=name):
                job_run = self._queue(enqueue)

                with ExitStack() as stack:
                    for target, kwargs in patches.items():
                        stack.enter_context(patch(target, **kwargs))
                    run_job.apply(args=[str(job_run.id)])

                job_run.refresh_from_db()
                self.assertNotEqual(job_run.status, JobRun.Status.PENDING)
                self.assertIn("worker", job_run.params_json)
