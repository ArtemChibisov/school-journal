from datetime import timedelta
from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone

from jobs.models import JobLog, JobRun
from jobs.tasks import run_job
from journal_links.models import DescriptorCriteriaCheckSchedule
from validation.descriptor_criteria_fill import JOB_TYPE
from validation.descriptor_criteria_scheduler import (
    OVERLAP_RETRY_MINUTES,
    run_due_descriptor_criteria_schedule,
)


class DescriptorCriteriaSchedulerTests(TestCase):
    def _due(self, now, **fields):
        schedule = DescriptorCriteriaCheckSchedule.load()
        schedule.is_enabled = True
        schedule.next_run_at = now - timedelta(minutes=1)
        for name, value in fields.items():
            setattr(schedule, name, value)
        schedule.save()
        return schedule

    def test_disabled_schedule_does_not_start_job(self):
        now = timezone.now()
        self._due(now, is_enabled=False)
        queue = Mock()

        result = run_due_descriptor_criteria_schedule(now=now, queue=queue)

        self.assertIsNone(result)
        queue.assert_not_called()
        self.assertFalse(JobRun.objects.filter(job_type=JOB_TYPE).exists())

    def test_a_due_schedule_queues_a_check_instead_of_running_it(self):
        now = timezone.now()
        schedule = self._due(now)
        queue = Mock()

        job_run = run_due_descriptor_criteria_schedule(now=now, queue=queue)

        queue.assert_called_once_with(job_run)
        self.assertEqual(job_run.status, JobRun.Status.PENDING)
        self.assertEqual(job_run.params_json["trigger"], "scheduled")
        self.assertEqual(job_run.params_json["schedule_id"], schedule.id)
        self.assertEqual(job_run.params_json["interval_minutes"], 30)
        self.assertEqual(job_run.params_json["active_job_timeout_minutes"], 120)
        self.assertTrue(job_run.logs.filter(message="Scheduled check queued").exists())

    def test_the_next_run_is_counted_from_the_start(self):
        now = timezone.now()
        self._due(now)

        job_run = run_due_descriptor_criteria_schedule(now=now, queue=Mock())

        schedule = DescriptorCriteriaCheckSchedule.load()
        self.assertEqual(schedule.last_started_at, now)
        self.assertEqual(schedule.last_job_run, job_run)
        self.assertEqual(schedule.next_run_at, now + timedelta(minutes=30))

    def test_running_job_prevents_overlap(self):
        now = timezone.now()
        self._due(now)
        JobRun.objects.create(job_type=JOB_TYPE, status=JobRun.Status.RUNNING, started_at=now)
        queue = Mock()

        result = run_due_descriptor_criteria_schedule(now=now, queue=queue)

        self.assertIsNone(result)
        queue.assert_not_called()
        self.assertEqual(JobRun.objects.filter(job_type=JOB_TYPE).count(), 1)
        schedule = DescriptorCriteriaCheckSchedule.load()
        self.assertEqual(schedule.next_run_at, now + timedelta(minutes=OVERLAP_RETRY_MINUTES))

    def test_stale_running_job_is_failed_before_new_schedule_starts(self):
        now = timezone.now()
        self._due(now, active_job_timeout_minutes=120)
        stale_job = JobRun.objects.create(
            job_type=JOB_TYPE,
            status=JobRun.Status.RUNNING,
            started_at=now - timedelta(minutes=121),
            result_json={"summary": {"old": True}},
        )

        job_run = run_due_descriptor_criteria_schedule(now=now, queue=Mock())

        self.assertIsNotNone(job_run)
        self.assertNotEqual(job_run.id, stale_job.id)
        stale_job.refresh_from_db()
        self.assertEqual(stale_job.status, JobRun.Status.FAILED)
        self.assertEqual(stale_job.finished_at, now)
        self.assertEqual(stale_job.result_json["timeout"]["timeout_minutes"], 120)
        self.assertTrue(
            JobLog.objects.filter(job_run=stale_job, message="Descriptor/criteria fill check timed out").exists()
        )
        self.assertEqual(JobRun.objects.filter(job_type=JOB_TYPE).count(), 2)

    def test_a_stale_pending_run_is_failed_too(self):
        """A run whose queue message was lost never leaves PENDING; only this sweep catches it."""

        now = timezone.now()
        self._due(now, active_job_timeout_minutes=120)
        lost = JobRun.objects.create(
            job_type=JOB_TYPE, status=JobRun.Status.PENDING, started_at=now - timedelta(minutes=121)
        )

        run_due_descriptor_criteria_schedule(now=now, queue=Mock())

        lost.refresh_from_db()
        self.assertEqual(lost.status, JobRun.Status.FAILED)

    def test_the_worker_records_when_a_scheduled_check_finished(self):
        now = timezone.now()
        self._due(now)
        job_run = run_due_descriptor_criteria_schedule(now=now, queue=Mock())

        def succeed(**kwargs):
            run = kwargs["job_run"]
            run.status = JobRun.Status.SUCCESS
            run.finished_at = timezone.now()
            run.save(update_fields=["status", "finished_at"])
            return run

        with patch("validation.descriptor_criteria_fill.run_descriptor_criteria_fill_check_job", side_effect=succeed):
            run_job.apply(args=[str(job_run.id)])

        job_run.refresh_from_db()
        schedule = DescriptorCriteriaCheckSchedule.load()
        self.assertEqual(job_run.status, JobRun.Status.SUCCESS)
        self.assertEqual(schedule.last_finished_at, job_run.finished_at)
        self.assertEqual(schedule.next_run_at, now + timedelta(minutes=30))
