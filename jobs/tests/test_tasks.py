from unittest.mock import patch

from datetime import timedelta

from django.db import OperationalError
from django.test import TestCase, override_settings
from django.utils import timezone

from jobs import tasks
from jobs.models import JobRun
from jobs.tasks import INTERRUPTED_CLAIM, fail_interrupted_runs, fail_stale_runs, queue_job, run_job
from notifications.models import NotificationEvent

FAKE_TYPE = "test_job"
SEEN: list[dict] = []


def record_adapter(job_run):
    """Registered for FAKE_TYPE: records what the run looked like while it ran."""

    SEEN.append({"status": job_run.status, "worker": (job_run.params_json or {}).get("worker")})
    job_run.status = JobRun.Status.SUCCESS
    job_run.save(update_fields=["status"])


def failing_adapter(job_run):
    raise RuntimeError("Drive said no")


def quiet_adapter(job_run):
    """Leaves the run as the runner left it: PARTIAL."""

    job_run.status = JobRun.Status.PARTIAL
    job_run.save(update_fields=["status"])


class RunJobTests(TestCase):
    def setUp(self):
        SEEN.clear()
        patcher = patch.dict(
            tasks.REGISTRY,
            {
                FAKE_TYPE: "jobs.tests.test_tasks:record_adapter",
                "failing_job": "jobs.tests.test_tasks:failing_adapter",
                "quiet_job": "jobs.tests.test_tasks:quiet_adapter",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, job_type=FAKE_TYPE, status=JobRun.Status.PENDING, **params):
        return JobRun.objects.create(job_type=job_type, status=status, params_json=params)

    def test_a_pending_run_is_claimed_and_runs_its_adapter(self):
        job_run = self._run(module_id=1)

        run_job.apply(args=[str(job_run.id)])

        self.assertEqual(len(SEEN), 1)
        self.assertEqual(SEEN[0]["status"], JobRun.Status.RUNNING)
        self.assertTrue(SEEN[0]["worker"]["hostname"])
        job_run.refresh_from_db()
        self.assertEqual(job_run.status, JobRun.Status.SUCCESS)
        self.assertEqual(job_run.params_json["module_id"], 1)

    def test_the_runners_final_status_is_kept(self):
        job_run = self._run(job_type="quiet_job")

        run_job.apply(args=[str(job_run.id)])

        job_run.refresh_from_db()
        self.assertEqual(job_run.status, JobRun.Status.PARTIAL)

    def test_a_run_that_is_not_pending_is_left_alone(self):
        """A redelivered message must not run a job again that already ran or is running."""

        for status in (JobRun.Status.RUNNING, JobRun.Status.SUCCESS, JobRun.Status.FAILED):
            with self.subTest(status=status):
                job_run = self._run(status=status)

                run_job.apply(args=[str(job_run.id)])

                job_run.refresh_from_db()
                self.assertEqual(job_run.status, status)
        self.assertEqual(SEEN, [])

    def test_an_exception_fails_the_run_and_releases_its_letter_claims(self):
        job_run = self._run(job_type="failing_job")
        claim = NotificationEvent.objects.create(
            job_run=job_run,
            teacher_name="Мария Иванова",
            channel=NotificationEvent.Channel.EMAIL,
            status=NotificationEvent.Status.PENDING,
            payload_hash="h",
        )

        run_job.apply(args=[str(job_run.id)])

        job_run.refresh_from_db()
        self.assertEqual(job_run.status, JobRun.Status.FAILED)
        self.assertEqual(job_run.result_json["error"]["type"], "RuntimeError")
        claim.refresh_from_db()
        self.assertEqual(claim.status, NotificationEvent.Status.ERROR)

    def test_an_unknown_job_type_fails_the_run(self):
        job_run = self._run(job_type="nobody_runs_this")

        run_job.apply(args=[str(job_run.id)])

        job_run.refresh_from_db()
        self.assertEqual(job_run.status, JobRun.Status.FAILED)
        self.assertIn("nobody_runs_this", job_run.result_json["error"]["message"])

    def test_a_missing_run_is_ignored(self):
        run_job.apply(args=["00000000-0000-0000-0000-000000000000"])

        self.assertEqual(SEEN, [])


class QueueJobTests(TestCase):
    def test_the_run_is_published_after_the_transaction_commits(self):
        job_run = JobRun.objects.create(job_type=FAKE_TYPE, status=JobRun.Status.PENDING)

        with patch.object(run_job, "delay") as delay:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                queue_job(job_run)
            delay.assert_not_called()
            for callback in callbacks:
                callback()

        delay.assert_called_once_with(str(job_run.id))

    def test_a_queue_that_cannot_be_reached_fails_the_run(self):
        job_run = JobRun.objects.create(job_type=FAKE_TYPE, status=JobRun.Status.PENDING)

        with patch.object(run_job, "delay", side_effect=OSError("Connection refused")):
            with self.captureOnCommitCallbacks(execute=True):
                queue_job(job_run)

        job_run.refresh_from_db()
        self.assertEqual(job_run.status, JobRun.Status.FAILED)
        self.assertIn("queue unavailable", job_run.result_json["error"]["message"])


class InterruptedRunTests(TestCase):
    def _running(self, hostname=None):
        params = {"worker": {"task_id": "t", "hostname": hostname}} if hostname else {}
        return JobRun.objects.create(job_type=FAKE_TYPE, status=JobRun.Status.RUNNING, params_json=params)

    def _claim(self, job_run):
        return NotificationEvent.objects.create(
            job_run=job_run,
            teacher_name="Мария Иванова",
            channel=NotificationEvent.Channel.EMAIL,
            status=NotificationEvent.Status.PENDING,
            payload_hash=f"h-{job_run.id}",
        )

    def test_a_restarted_worker_fails_only_its_own_runs(self):
        mine = self._running("celery@worker")
        other_host = self._running("celery@elsewhere")
        no_marker = self._running()
        pending = JobRun.objects.create(job_type=FAKE_TYPE, status=JobRun.Status.PENDING)
        claim = self._claim(mine)
        other_claim = self._claim(other_host)

        failed = fail_interrupted_runs("celery@worker")

        self.assertEqual(failed, 1)
        for job_run, status in (
            (mine, JobRun.Status.FAILED),
            (other_host, JobRun.Status.RUNNING),
            (no_marker, JobRun.Status.RUNNING),
            (pending, JobRun.Status.PENDING),
        ):
            job_run.refresh_from_db()
            self.assertEqual(job_run.status, status)
        claim.refresh_from_db()
        self.assertEqual(claim.status, NotificationEvent.Status.ERROR)
        self.assertEqual(claim.error_message, INTERRUPTED_CLAIM)
        other_claim.refresh_from_db()
        self.assertEqual(other_claim.status, NotificationEvent.Status.PENDING)


@override_settings(JOB_STALE_AFTER_MINUTES=60)
class StaleRunTests(TestCase):
    """A run nothing will ever finish: its pool process was killed, or its message was lost."""

    def _run(self, status, minutes_ago, job_type="validation"):
        return JobRun.objects.create(
            job_type=job_type, status=status, started_at=timezone.now() - timedelta(minutes=minutes_ago)
        )

    def test_old_pending_and_running_runs_are_failed(self):
        old_pending = self._run(JobRun.Status.PENDING, 61)
        old_running = self._run(JobRun.Status.RUNNING, 61, job_type="module_review_reports")
        young = self._run(JobRun.Status.RUNNING, 30)
        finished = self._run(JobRun.Status.SUCCESS, 600)
        claim = NotificationEvent.objects.create(
            job_run=old_running,
            teacher_name="x",
            channel=NotificationEvent.Channel.EMAIL,
            status=NotificationEvent.Status.PENDING,
            payload_hash="h",
        )

        failed = fail_stale_runs()

        self.assertEqual(failed, 2)
        for job_run, status in (
            (old_pending, JobRun.Status.FAILED),
            (old_running, JobRun.Status.FAILED),
            (young, JobRun.Status.RUNNING),
            (finished, JobRun.Status.SUCCESS),
        ):
            job_run.refresh_from_db()
            self.assertEqual(job_run.status, status)
        claim.refresh_from_db()
        self.assertEqual(claim.status, NotificationEvent.Status.ERROR)

    def test_job_types_outside_the_queue_are_left_to_their_own_code(self):
        other = self._run(JobRun.Status.RUNNING, 600, job_type="register_generation")

        fail_stale_runs()

        other.refresh_from_db()
        self.assertEqual(other.status, JobRun.Status.RUNNING)

    def test_the_scheduler_loop_sweeps_on_every_tick(self):
        from django.core.management import call_command

        with patch("validation.management.commands.run_descriptor_criteria_scheduler.fail_stale_runs") as sweep, patch(
            "validation.management.commands.run_descriptor_criteria_scheduler.run_due_descriptor_criteria_schedule"
        ):
            call_command("run_descriptor_criteria_scheduler", "--once")

        sweep.assert_called_once()


class ClaimRetryTests(TestCase):
    def setUp(self):
        SEEN.clear()
        patcher = patch.dict(tasks.REGISTRY, {FAKE_TYPE: "jobs.tests.test_tasks:record_adapter"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_database_error_while_claiming_retries_the_task(self):
        """Acked and dropped, the message would leave the run PENDING for good."""

        job_run = JobRun.objects.create(job_type=FAKE_TYPE, status=JobRun.Status.PENDING)
        real_claim = tasks._claim
        calls = []

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise OperationalError("server closed the connection unexpectedly")
            return real_claim(*args, **kwargs)

        with patch("jobs.tasks._claim", side_effect=flaky), patch.object(run_job, "retry_backoff", False):
            run_job.apply(args=[str(job_run.id)])

        job_run.refresh_from_db()
        self.assertEqual(len(calls), 2)
        self.assertEqual(job_run.status, JobRun.Status.SUCCESS)


@override_settings(JOB_STALE_AFTER_MINUTES=360, PARENT_SEND_ACTIVE_TIMEOUT_MINUTES=720)
class StaleRunTimeoutTests(TestCase):
    def _run(self, job_type, minutes_ago):
        return JobRun.objects.create(
            job_type=job_type,
            status=JobRun.Status.RUNNING,
            started_at=timezone.now() - timedelta(minutes=minutes_ago),
        )

    def test_a_mailing_allowed_longer_is_not_cut_short(self):
        mailing = self._run("parent_reports_send", 400)

        fail_stale_runs()

        mailing.refresh_from_db()
        self.assertEqual(mailing.status, JobRun.Status.RUNNING)

    def test_a_fill_check_with_a_longer_schedule_timeout_is_not_cut_short(self):
        from journal_links.models import DescriptorCriteriaCheckSchedule

        schedule = DescriptorCriteriaCheckSchedule.load()
        schedule.active_job_timeout_minutes = 600
        schedule.save()
        check = self._run("descriptor_criteria_fill_check", 400)

        fail_stale_runs()

        check.refresh_from_db()
        self.assertEqual(check.status, JobRun.Status.RUNNING)

    def test_other_jobs_still_use_the_general_bound(self):
        report = self._run("module_review_reports", 400)

        fail_stale_runs()

        report.refresh_from_db()
        self.assertEqual(report.status, JobRun.Status.FAILED)


class ClaimRetryWindowTests(TestCase):
    def test_retries_outlast_a_database_restart(self):
        """Five jittered retries gave up within about 30 seconds and dropped the message."""

        delays = [min(run_job.retry_backoff_max, 2 ** attempt) for attempt in range(run_job.max_retries)]

        self.assertFalse(run_job.retry_jitter)
        self.assertGreaterEqual(sum(delays), 30 * 60)
