from typing import Any

from django.utils import timezone

from jobs.models import JobLog, JobRun


def log_step(
    job_run: JobRun,
    level: str,
    message: str,
    context: dict[str, Any] | None = None,
) -> JobLog:
    return JobLog.objects.create(
        job_run=job_run,
        level=level,
        message=message,
        context_json=context or {},
    )


def with_worker_marker(job_run: JobRun, params: dict[str, Any]) -> dict[str, Any]:
    """`params` plus the worker marker the run already carries (see `jobs.tasks.run_job`).

    A runner that rewrites a claimed run's params must keep it: a restarted worker finds the
    runs it was doing by that marker.
    """

    worker = (job_run.params_json or {}).get("worker")
    return {**params, "worker": worker} if worker else dict(params)


def start_run(
    job_run: JobRun | None,
    *,
    job_type: str,
    params: dict[str, Any],
    initiated_by=None,
) -> JobRun:
    """A RUNNING run: a new one when called directly, or the queued run the worker claimed."""

    if job_run is None:
        return JobRun.objects.create(
            job_type=job_type,
            status=JobRun.Status.RUNNING,
            started_at=timezone.now(),
            params_json=params,
            initiated_by=initiated_by,
        )
    job_run.status = JobRun.Status.RUNNING
    job_run.started_at = job_run.started_at or timezone.now()
    job_run.finished_at = None
    job_run.params_json = with_worker_marker(job_run, params)
    job_run.save(update_fields=["status", "started_at", "finished_at", "params_json"])
    return job_run


def create_pending(*, job_type: str, params: dict[str, Any], initiated_by=None) -> JobRun:
    return JobRun.objects.create(
        job_type=job_type,
        status=JobRun.Status.PENDING,
        started_at=timezone.now(),
        params_json=params,
        initiated_by=initiated_by,
    )
