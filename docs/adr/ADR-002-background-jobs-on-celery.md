# ADR-002: Background jobs on Celery with a Redis broker

- Status: Accepted
- Date: 2026-12-13
- Plan: `docs/plans/completed/20261210-review-fixes.md` (Tasks 8-11)

## Context

Long jobs - the parent mailing, journal checks, module reports, the AI criteria review - ran as daemon
threads inside gunicorn workers, and a few ran inside the HTTP request itself. A deploy or a gunicorn
worker restart killed the thread and left its `JobRun` `PENDING` or `RUNNING` for ever; a mailing could
stop halfway with nothing recording which families had their letter. Requests that read every journal
from Google could exceed gunicorn's timeout, and the Telegram webhook asked OpenAI before answering, so
Telegram resent the update.

## Decision

1. **Celery with Redis as the broker.** A `worker` service runs every job; a `redis` service holds the
   queue. Locally, with `DEBUG` and no broker, jobs run eagerly inside the request.
2. **One task, a registry of adapters.** `jobs.tasks.run_job(job_run_id)` runs any `JobRun`. An explicit
   dict maps `job_type` to an adapter that rebuilds the runner's arguments from `params_json`; tasks are
   not autodiscovered.
3. **At-least-once delivery, made safe by state.** `task_acks_late`, prefetch 1, a 6-hour visibility
   timeout. `run_job` claims a run only if it is `PENDING` (row lock, `PENDING` -> `RUNNING`, worker
   marker with hostname and claim time), so a redelivered message does nothing.
4. **Publish after commit.** `queue_job` uses `transaction.on_commit`; a broker that cannot be reached
   fails the run at once ("queue unavailable").
5. **Interrupted runs are failed, not resumed.** A worker that starts fails the runs it had taken; the
   scheduler fails any queued run active longer than `JOB_STALE_AFTER_MINUTES`. Parent letters are
   claimed one by one before SMTP, so sending again after an interruption skips what already went and
   lists the letters whose fate is unknown.

## Alternatives considered

- **Keep threads, add a cleanup of stale runs.** Cheapest, but a mailing still dies with every deploy
  and someone has to restart it by hand; requests still time out.
- **Run jobs in the existing `scheduler` container from a database queue.** No new infrastructure, but
  it reimplements claiming, retries and concurrency that Celery already provides, and the scheduler
  would mix two responsibilities.
- **RQ.** Simpler than Celery, but no late acknowledgement or per-task retry policy out of the box, and
  less common in job listings.

## Consequences

- Two more containers (`redis`, `worker`) in `docker-compose.server.yml`; the `scheduler` needs the
  broker URL.
- A deploy during a mailing interrupts it: the run is failed and the admin sends again. Automatic
  resume and a separate mail queue are deliberately left out.
- With `--concurrency=2`, one long mailing and one AI review fill the worker and scheduled checks wait.
- Tests call `run_job` directly and patch `delay`; CI needs no broker.
