from unittest.mock import patch

from django.test import TestCase

from jobs import tasks
from jobs.models import JobRun
from jobs.tasks import INTERRUPTED_CLAIM, fail_interrupted_runs, queue_job, run_job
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
