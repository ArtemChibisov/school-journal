from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from jobs.models import JobLog, JobRun
from jobs.services import log_step
from jobs.tasks import queue_job
from journal_links.models import DescriptorCriteriaCheckSchedule
from validation.descriptor_criteria_fill import JOB_TYPE

logger = logging.getLogger(__name__)

SCHEDULER_POLL_SECONDS = 60
OVERLAP_RETRY_MINUTES = 5
ACTIVE_JOB_STATUSES = [JobRun.Status.PENDING, JobRun.Status.RUNNING]
DEFAULT_ACTIVE_JOB_TIMEOUT_MINUTES = 120



def _next_run_after(base_time, interval_minutes: int):
    return base_time + timedelta(minutes=interval_minutes)


def _positive_minutes(value: int | None, default: int) -> int:
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, minutes)


def _scheduled_params(schedule: DescriptorCriteriaCheckSchedule) -> dict:
    return {
        "class_code": None,
        "all_active": True,
        "trigger": "scheduled",
        "schedule_id": schedule.id,
        "interval_minutes": schedule.interval_minutes,
        "active_job_timeout_minutes": schedule.active_job_timeout_minutes,
    }


def _has_active_descriptor_criteria_job() -> bool:
    return JobRun.objects.filter(job_type=JOB_TYPE, status__in=ACTIVE_JOB_STATUSES).exists()


def _mark_stale_active_descriptor_criteria_jobs(*, now, timeout_minutes: int) -> int:
    timeout_minutes = _positive_minutes(timeout_minutes, DEFAULT_ACTIVE_JOB_TIMEOUT_MINUTES)
    stale_before = now - timedelta(minutes=timeout_minutes)
    stale_jobs = list(
        JobRun.objects.filter(job_type=JOB_TYPE, status__in=ACTIVE_JOB_STATUSES)
        .filter(Q(started_at__lt=stale_before) | Q(started_at__isnull=True))
        .order_by("started_at", "id")
    )
    for job_run in stale_jobs:
        previous_status = job_run.status
        previous_started_at = job_run.started_at
        result_json = job_run.result_json if isinstance(job_run.result_json, dict) else {}
        result_json["error"] = "Descriptor/criteria fill check timed out"
        result_json["timeout"] = {
            "timeout_minutes": timeout_minutes,
            "marked_failed_at": now.isoformat(),
            "previous_status": previous_status,
            "previous_started_at": previous_started_at.isoformat() if previous_started_at else None,
        }
        result_json.setdefault("summary", {})
        result_json.setdefault("rows", [])
        result_json.setdefault("tables", [])
        job_run.status = JobRun.Status.FAILED
        job_run.finished_at = now
        job_run.result_json = result_json
        job_run.save(update_fields=["status", "finished_at", "result_json"])
        log_step(
            job_run=job_run,
            level=JobLog.Level.ERROR,
            message="Descriptor/criteria fill check timed out",
            context={
                "timeout_minutes": timeout_minutes,
                "previous_status": previous_status,
                "previous_started_at": previous_started_at.isoformat() if previous_started_at else None,
            },
        )
    return len(stale_jobs)


def run_due_descriptor_criteria_schedule(
    *,
    now=None,
    queue: Callable[[JobRun], None] = queue_job,
) -> JobRun | None:
    """Queue the scheduled check when it is due; the worker runs it.

    The next run is counted from this start, not from when the check finishes: the scheduler no
    longer waits for it. A check that is still going when the next one is due is caught by the
    overlap retry below, and one stuck for longer than the timeout is failed by the sweep - the
    only sweep that also fails a run left PENDING by a lost queue message.
    """

    now = now or timezone.now()
    schedule = DescriptorCriteriaCheckSchedule.load()
    logger.info("Scheduler tick")

    if not schedule.is_enabled:
        logger.info("Schedule disabled")
        return None

    if schedule.next_run_at is None:
        schedule.next_run_at = now
        schedule.save(update_fields=["next_run_at", "updated_at"])

    if schedule.next_run_at and schedule.next_run_at > now:
        return None

    stale_count = _mark_stale_active_descriptor_criteria_jobs(
        now=now,
        timeout_minutes=schedule.active_job_timeout_minutes,
    )
    if stale_count:
        logger.warning("Stale descriptor checks marked failed", extra={"stale_count": stale_count})

    if _has_active_descriptor_criteria_job():
        schedule.next_run_at = _next_run_after(now, OVERLAP_RETRY_MINUTES)
        schedule.save(update_fields=["next_run_at", "updated_at"])
        logger.info("Scheduled check skipped: previous run still running")
        return None

    params = _scheduled_params(schedule)
    with transaction.atomic():
        job_run = JobRun.objects.create(
            job_type=JOB_TYPE,
            status=JobRun.Status.PENDING,
            started_at=now,
            params_json=params,
        )
        schedule.last_started_at = now
        schedule.last_job_run = job_run
        schedule.next_run_at = _next_run_after(now, schedule.interval_minutes)
        schedule.save(update_fields=["last_started_at", "last_job_run", "next_run_at", "updated_at"])
        log_step(
            job_run=job_run,
            level=JobLog.Level.INFO,
            message="Scheduled check queued",
            context=params,
        )
        queue(job_run)

    logger.info("Scheduled check queued", extra={"job_run_id": str(job_run.id)})
    return job_run
