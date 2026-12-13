"""One Celery task that runs any JobRun, and the registry that says how.

The web side creates a PENDING `JobRun` and calls `queue_job`. The worker's `run_job` claims the
run (PENDING -> RUNNING, in one locked update), records which worker took it, and calls the
adapter registered for its `job_type`. The adapter rebuilds the runner's arguments from
`params_json` and lets the runner write the final status.

Delivery is at least once: the broker redelivers a message whose worker died before it acked
(`task_acks_late`). A redelivered message finds the run no longer PENDING and does nothing, so
an interrupted run is never silently resumed. It is failed instead, and somebody decides whether
to start it again:

- `fail_interrupted_runs`, when a worker starts again, fails the runs it had taken;
- `fail_stale_runs`, on every scheduler tick, fails any queued run active for longer than
  `JOB_STALE_AFTER_MINUTES` - a pool process killed while the worker lived on, or a message lost
  while its run was still PENDING;
- a database error while claiming retries the task for about an hour before giving up.
"""

from __future__ import annotations

import importlib
import logging
import socket
from datetime import timedelta
from typing import Callable

from celery import shared_task
from celery.signals import worker_ready
from django.conf import settings
from django.db import InterfaceError, OperationalError, transaction
from django.utils import timezone

from jobs.models import JobRun
from notifications.models import NotificationEvent

logger = logging.getLogger(__name__)

# job_type -> "module.path:adapter". Imported lazily, when a run of that type is taken.
REGISTRY: dict[str, str] = {
    "parent_reports_check": "pipeline.parent_reports:run_check_job",
    "parent_reports_send": "pipeline.parent_reports:run_send_job",
    "module_review_reports": "pipeline.module_review_reports:run_queued_job",
    "module_pdf_reports": "pipeline.module_pdf_reports:run_queued_job",
    "module_pdf_scan": "pipeline.module_pdf_scan:run_queued_job",
    "prepare_student_review_reports": "pipeline.student_review_reports:run_queued_job",
    "ai_criteria_class_review": "pipeline.ai_criteria_review:run_queued_job",
    "descriptor_criteria_fill_check": "validation.descriptor_criteria_fill:run_queued_job",
    "validation": "validation.job_runner:run_queued_validation",
    "check_missing_data": "validation.job_runner:run_queued_missing_data_check",
    "grade_value_check": "validation.grade_value_check:run_queued_job",
    "teacher_criteria_recheck": "notifications.recheck:run_queued_job",
}

# Error messages of letter claims released without knowing whether SMTP took the letter. The run
# page lists those students: their families may have the letter, or may not.
RELEASED_PREFIX = "released:"
INTERRUPTED_PREFIX = "interrupted:"
UNCONFIRMED_PREFIXES = (RELEASED_PREFIX, INTERRUPTED_PREFIX)
INTERRUPTED_CLAIM = f"{INTERRUPTED_PREFIX} the worker stopped mid-send; this letter may or may not have been sent"
FAILED_CLAIM = f"{RELEASED_PREFIX} the run failed before this letter was confirmed"
STALE_CLAIM = f"{RELEASED_PREFIX} the run was abandoned before this letter was confirmed"


def _adapter(job_type: str) -> Callable[[JobRun], object]:
    path = REGISTRY.get(job_type)
    if not path:
        raise LookupError(f"unknown job type: {job_type}")
    module_name, _, name = path.partition(":")
    return getattr(importlib.import_module(module_name), name)


def _fail(job_run: JobRun, *, error_type: str, message: str) -> None:
    job_run.status = JobRun.Status.FAILED
    job_run.finished_at = timezone.now()
    job_run.result_json = {"error": {"type": error_type, "message": message[:500]}}
    job_run.save(update_fields=["status", "finished_at", "result_json"])


def release_claims(job_run: JobRun, message: str) -> None:
    """Turn the run's PENDING letter claims into ERROR, so their families are not blocked."""

    NotificationEvent.objects.filter(
        job_run=job_run, channel=NotificationEvent.Channel.EMAIL, status=NotificationEvent.Status.PENDING
    ).update(status=NotificationEvent.Status.ERROR, error_message=message)


def _claim(job_run_id: str, *, task_id: str, hostname: str) -> JobRun | None:
    with transaction.atomic():
        job_run = (
            JobRun.objects.select_for_update()
            .filter(pk=job_run_id, status=JobRun.Status.PENDING)
            .first()
        )
        if job_run is None:
            return None
        job_run.status = JobRun.Status.RUNNING
        job_run.started_at = job_run.started_at or timezone.now()
        job_run.params_json = {
            **(job_run.params_json or {}),
            # claimed_at: when work began, as opposed to started_at, set when the run was queued.
            "worker": {"task_id": task_id, "hostname": hostname, "claimed_at": timezone.now().isoformat()},
        }
        job_run.save(update_fields=["status", "started_at", "params_json"])
        return job_run


@shared_task(
    bind=True,
    name="jobs.run_job",
    acks_late=True,
    # Only the claim can raise out of the task (the adapter's errors end on the run). A database
    # that is briefly away must not cost the message: Celery acks a failed task, and the run
    # would stay PENDING with nothing to take it.
    autoretry_for=(OperationalError, InterfaceError),
    # 1, 2, 4 ... seconds, then every 5 minutes: about an hour in all, longer than a database
    # restart or a full disk being cleared. No jitter, so the window is the window.
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=False,
    max_retries=20,
)
def run_job(self, job_run_id: str) -> str:
    hostname = self.request.hostname or socket.gethostname()
    job_run = _claim(job_run_id, task_id=self.request.id or "", hostname=hostname)
    if job_run is None:
        logger.info("Job run %s is not pending; nothing to do", job_run_id)
        return "skipped"

    try:
        _adapter(job_run.job_type)(job_run)
    except Exception as exc:  # noqa: BLE001 - every failure must end on the run, not in the log only
        logger.exception("Job run %s failed", job_run_id)
        job_run.refresh_from_db()
        _fail(job_run, error_type=exc.__class__.__name__, message=str(exc))
        release_claims(job_run, FAILED_CLAIM)
        return "failed"
    return "done"


def queue_job(job_run: JobRun) -> None:
    """Publish the run once the transaction that created it commits.

    Published earlier, a fast worker could look for a run that is not committed yet. A broker
    that cannot be reached fails the run at once rather than leaving it PENDING for ever.
    """

    job_run_id = str(job_run.pk)

    def publish() -> None:
        try:
            run_job.delay(job_run_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Could not queue job run %s", job_run_id)
            stored = JobRun.objects.filter(pk=job_run_id).first()
            if stored is not None and stored.status == JobRun.Status.PENDING:
                _fail(stored, error_type="QueueUnavailable", message=f"queue unavailable: {exc}")

    transaction.on_commit(publish)


def fail_interrupted_runs(hostname: str) -> int:
    """Fail the runs this worker had taken when it stopped, and release their letter claims.

    Only runs marked with this worker's hostname: another worker's runs may still be going, and
    a run without a marker was never taken by a worker at all.
    """

    interrupted = JobRun.objects.filter(
        status=JobRun.Status.RUNNING, params_json__worker__hostname=hostname
    )
    count = 0
    for job_run in interrupted:
        _fail(job_run, error_type="Interrupted", message=f"the worker {hostname} restarted during this run")
        release_claims(job_run, INTERRUPTED_CLAIM)
        count += 1
    return count


def _own_timeout_minutes(job_type: str) -> int:
    """The timeout a job type already has elsewhere, or 0 when it has none."""

    if job_type == "parent_reports_send":
        return int(getattr(settings, "PARENT_SEND_ACTIVE_TIMEOUT_MINUTES", 0) or 0)
    if job_type == "descriptor_criteria_fill_check":
        from journal_links.models import DescriptorCriteriaCheckSchedule

        return int(DescriptorCriteriaCheckSchedule.load().active_job_timeout_minutes or 0)
    return 0


def fail_stale_runs(*, now=None) -> int:
    """Fail queued runs that have been PENDING or RUNNING for longer than any job takes.

    Nothing else would: a pool process killed by the OOM killer while its worker lived on never
    runs the adapter's error handling, and a message lost while its run was PENDING is never
    taken. Only job types that go through the queue are swept; the others finish in the request
    or in their own command.
    """

    now = now or timezone.now()
    general = int(getattr(settings, "JOB_STALE_AFTER_MINUTES", 360))
    active = JobRun.objects.filter(
        job_type__in=list(REGISTRY),
        status__in=[JobRun.Status.PENDING, JobRun.Status.RUNNING],
        started_at__lt=now - timedelta(minutes=general),
    )
    count = 0
    for job_run in active:
        # A job type with its own, longer timeout keeps it: the operator raised it on purpose.
        minutes = max(general, _own_timeout_minutes(job_run.job_type))
        if job_run.started_at >= now - timedelta(minutes=minutes):
            continue
        _fail(job_run, error_type="Abandoned", message=f"still {job_run.status} after {minutes} minutes")
        release_claims(job_run, STALE_CLAIM)
        count += 1
    if count:
        logger.warning("Failed %s abandoned run(s)", count)
    return count


@worker_ready.connect
def _on_worker_ready(sender=None, **kwargs) -> None:
    hostname = getattr(sender, "hostname", "") or ""
    if hostname:
        count = fail_interrupted_runs(hostname)
        if count:
            logger.warning("Failed %s run(s) interrupted on %s", count, hostname)
