# Fixes from the 2026-12-10 whole-repository review

## Overview
- A multi-agent review of `main` at `936d5d7` (revmux, `comprehensive` profile: three Claude agents and one
  Codex agent, every finding re-checked by a verify stage) found one security hole, five
  places where a parent letter can reach the wrong family, every class or the same family twice, and a
  set of reliability, CI and configuration problems.
- Status (2026-12-13): a portfolio project with no remote deployment. The `Deploy` workflow is disabled
  on GitHub (it never had a server configured); CI runs the full suite on every push and pull request.
  Steps below that mention production describe what a future deployment needs, not actions to take now.
- This plan fixes them in order of harm: the CI gate first (the only check before code lands on `main`), then security,
  then wrong or duplicate letters, then background jobs and the Google integration, then configuration
  and dead code. What is deliberately left is listed at the end.
- Background jobs move from daemon threads inside gunicorn to Celery workers with a Redis broker. A
  redeploy then no longer leaves runs stuck as PENDING/RUNNING forever and no longer takes a request
  worker hostage. It still interrupts a run that is executing: the run is marked FAILED
  "worker restarted", letters already sent stay recorded, letters whose send was in flight are marked
  "interrupted, check before resending", and an admin presses send again; dedupe skips what was sent.
  Automatic resume is out of scope (see "Deliberately left").
- The review record is local and not committed: `.revmux/tasks/full-review/01-initial/report.md` and
  `findings.json` (excluded via `.git/info/exclude`). The plan itself was reviewed by a plan-review agent
  against the code; its corrections are folded in.

## Context (from discovery)
- Django 5, Python 3.12; Postgres in the compose files, SQLite and Postgres in CI (`.github/workflows/ci.yml`); tests run with
  `python manage.py test`; settings in `admin_panel/settings.py`; a disabled `.github/workflows/deploy.yml`
  would deploy with `docker-compose.server.yml` (`web`, `db`, `scheduler` running
  `run_descriptor_criteria_scheduler` with `DJANGO_RUN_STARTUP_TASKS: "0"`); `docker-compose.prod.yml`
  adds a Caddy `proxy`.
- Background work: `threading.Thread(daemon=True)` in `pipeline/parent_reports.py:441`,
  `pipeline/ai_criteria_review.py:404`, `pipeline/module_pdf_reports.py:63`,
  `pipeline/module_pdf_scan.py:55`, `pipeline/module_review_reports.py:174`,
  `pipeline/student_review_reports.py:105`, `validation/descriptor_criteria_fill.py:453`.
  Runs are tracked in `jobs.models.JobRun` (statuses `PENDING`, `RUNNING`, `SUCCESS`, `PARTIAL`, `FAILED`);
  parent-report runs never move to `RUNNING` today. Only the descriptor job has a stale-run sweep
  (`validation/descriptor_criteria_scheduler.py:53`), which also handles stale PENDING.
- Long Google/OpenAI work inside the HTTP request: missing-data check (`jobs/views.py:349`,
  `journal_links/views.py:441`), link validation (`journal_links/views.py:432`), grade value check
  (`journal_links/views.py:537`), access preflight (`google_integration/views.py:54`), teacher recheck
  with OpenAI inside the Telegram webhook (the teacher's "done" reply -> `run_teacher_recheck_job`).
- Parent letters: `pipeline/parent_reports.py` (`class_codes_for`, `_codes_for_run`, `enqueue`,
  `_run_in_thread`, `_already_sent`, `scan_class`), view `pipeline/views.py:259`. Dedupe through
  `notifications.models.NotificationEvent.payload_hash`, statuses `SENT`/`SKIPPED`/`ERROR`, shared with
  Telegram reminders, which legitimately repeat the same hash across runs; `resend=True` creates repeated
  SENT rows on purpose. A second, legacy sender exists: `pipeline/management/commands/send_parent_reports.py`
  -> `parent_reports_job_runner` -> `services_parent_reports.py`, with its own hash scheme.
- Telegram: `notifications/views.py:253` (`telegram_webhook`), routed at `admin_panel/urls.py:33`; the
  webhook is registered by hand, no `setWebhook` call in the code.
- Google: `google_integration/credentials.py` (`oauth_token_credentials` rewrites `rt.json` in place at
  line ~105, `build_credentials`); separate access-mode parser and credential builder in
  `validation/job_runner.py:37-145`; more `from_authorized_user_file` copies in
  `pipeline/services_upload.py`, `pipeline/services_pdf.py`, `pipeline/services_download.py`,
  `validation/descriptor_criteria_report.py`.

## Development Approach
- **testing approach**: TDD - for every bug, first a test that reproduces it and fails, then the fix
- complete each task fully before moving to the next
- make small, focused changes; one task = one PR-sized change
- **CRITICAL: every task MUST include new/updated tests** for code changes in that task
  - tests are not optional - they are a required part of the checklist
  - write unit tests for new functions/methods
  - write unit tests for modified functions/methods
  - add new test cases for new code paths
  - update existing test cases if behavior changes
  - tests cover both success and error scenarios
- **CRITICAL: all tests must pass before starting next task** - no exceptions
- **CRITICAL: update this plan file when scope changes during implementation**
- run tests after each change
- maintain backward compatibility

## Testing Strategy
- **unit tests**: required for every task; Django `TestCase`, external services (Telegram, SMTP, Google,
  OpenAI) mocked as the existing tests do
- **concurrency**: CI uses SQLite, where `select_for_update` is a no-op and tests are not concurrent.
  Test the logic (an existing claim or active run is honoured), not real races: simulate the second
  runner with a pre-inserted PENDING claim or active run. Task 0 adds a Postgres job to CI so the
  partial unique index and row locks run against the real engine.
- **Celery**: `CELERY_TASK_ALWAYS_EAGER` is read once at app config, so test settings set it through the
  environment the test runner uses (`CELERY_TASK_ALWAYS_EAGER=1` in CI and in a `settings` branch for
  `manage.py test`), not with `override_settings`. Code that queues with `transaction.on_commit` is
  tested with `self.captureOnCommitCallbacks(execute=True)`.
- **local development**: with `DEBUG` on and no `CELERY_BROKER_URL`, tasks run eagerly so `runserver`
  works without Redis; `docker-compose.yml` gets a `redis` service for anyone who wants the real thing.
- **e2e tests**: the project has none; UI changes are covered by view tests with the Django test client

## Progress Tracking
- mark completed items with `[x]` immediately when done
- add newly discovered tasks with ➕ prefix
- document issues/blockers with ⚠️ prefix
- update plan if implementation deviates from original scope
- keep plan in sync with actual work done

## Solution Overview
- **CI first**: CI runs the whole suite on SQLite and Postgres before anything else changes, because
  `main` is what the portfolio shows and what a future deployment would ship.
- **Telegram**: authenticate the webhook with Telegram's `secret_token` (header
  `X-Telegram-Bot-Api-Secret-Token`, constant-time compare) and bind a chat only through the per-teacher
  `register_<token>` deep link. A management command registers the webhook with the secret.
- **Letters**: an explicit selection that resolves to no class is an error, never "all classes"; a run
  stores the raw selection so the form can be rebuilt from it; module reports read the selected
  module's `ClassRegister`; a class with critical import issues is never deactivated.
- **Duplicates, two layers**:
  1. one parent-report send at a time: `enqueue` locks the module row
     (`SchoolModule.objects.select_for_update().get(pk=...)`), checks for an active send run younger than
     a timeout, and creates the new run in the same transaction;
  2. a per-letter claim: a `NotificationEvent` row with status `PENDING` and a partial unique constraint
     on `payload_hash` for `channel="email", status="pending"` only. Flow: insert claim (IntegrityError
     -> another sender holds it, skip) -> unless `resend`, a SENT row for that key already exists -> drop
     the claim, skip -> SMTP -> update the claim to `SENT` (or `SKIPPED` for a test address, `ERROR` on
     failure). In-flight claims only, so Telegram and history are untouched and no data migration is needed.
- **Background jobs on Celery**: the web view creates the `JobRun` and queues `run_job(job_run_id)` with
  `transaction.on_commit`; `run_job` atomically moves `PENDING -> RUNNING`
  (`filter(status=PENDING).update(...) == 1`), records the Celery task id and worker hostname in the run,
  looks up the runner in an explicit registry, and lets the runner set the final status. On
  `worker_ready` a worker fails only runs that carry its own hostname and are still `RUNNING`, and turns
  their `PENDING` letter claims into `ERROR` "interrupted, may or may not have been sent". A publish
  failure marks the run `FAILED` immediately.
- **Google**: one credential path (`google_integration.credentials`) for every caller, an atomic token
  file write, refresh errors surface as `GoogleIntegrationError` ("Reconnect Google"), `service_account`
  works end to end.

## Technical Details
- New settings: `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_WEBHOOK_URL` (both required when
  `TELEGRAM_BOT_TOKEN` is set and `DEBUG` is off), `CELERY_BROKER_URL` (default
  `redis://redis:6379/0`), `CELERY_TASK_ALWAYS_EAGER`, `CELERY_BROKER_TRANSPORT_OPTIONS=
  {"visibility_timeout": 6 * 3600}`, `PARENT_SEND_ACTIVE_TIMEOUT_MINUTES` (default 360).
- `NotificationEvent.Status` gains `PENDING = "pending"` (AlterField migration, no data change); new
  `UniqueConstraint(fields=["payload_hash"], condition=Q(channel="email", status="pending"),
  name="notification_email_claim_unique")`. The claim `create` runs in its own `transaction.atomic()`
  savepoint so an `IntegrityError` does not break the surrounding transaction. The claim key stays the
  plain letter key used by `scan_class` and `_already_sent`; a redelivered resend run also skips keys
  that already have a SENT row for the same `job_run`.
- Job registry: an explicit dict in `jobs/tasks.py` `{job_type: "module.path:adapter"}`, imported lazily,
  so the worker never depends on autodiscovery. Each adapter rebuilds the runner's arguments from
  `params_json`. Note the opposite meanings of an empty class list: in `module_review_reports.py:162`
  `class_codes or []` means all classes; adapters keep each job's existing meaning.
- `JobRun` worker marker: `params_json["worker"] = {"task_id": ..., "hostname": ...}`, set when `run_job`
  claims the run.
- Compose, in `docker-compose.server.yml` and `docker-compose.prod.yml`: `redis` (`redis:7-alpine`, no
  published port, healthcheck) and `worker` (`celery -A admin_panel worker -l info --concurrency=2`,
  same image and env as `web`, `DJANGO_RUN_STARTUP_TASKS: "0"`, the same `creds_data`, `media_data`,
  `logs_data` volumes, `depends_on: db, redis`, `stop_grace_period: 2m`). With concurrency 2, one long
  mailing and one AI review fill the worker and scheduled checks wait; a separate mail queue can come later.

## What Goes Where
- **Implementation Steps** (`[ ]` checkboxes): code, tests, compose and CI files, documentation in this
  repository
- **Post-Completion** (no checkboxes): what a future deployment needs (secrets, webhook registration,
  Redis and the worker, cleanup of orphaned runs) and manual checks with realistic data

## Implementation Steps

### Task 0: Run the whole test suite in CI and before deploy

**Files:**
- Modify: `.github/workflows/ci.yml` (line 75), `.github/workflows/deploy.yml` (line 80)
- Modify: `pipeline/tests/test_job_runner.py`

- [x] replace the app list with `python manage.py test` so `google_integration`, `admin_panel` and
      `webapp` tests run before every deploy
- [x] add a CI job with a Postgres service (`POSTGRES_HOST` set) running the same suite: a
      `database: [sqlite, postgres]` matrix in both `ci.yml` and the deploy gate in `deploy.yml`
- [x] run the full suite locally and fix any test that broke while it was not run: on Linux the three
      apps that were left out pass; on Postgres three `BuildCriteriaJobTests` failed because the download
      mock hardcoded `link_id: 1` (Postgres sequences are not reset when a test rolls back), fixed to use
      the created link's id
- [x] run tests - must pass before next task: 970 tests OK on SQLite and on Postgres 17 (Linux, WSL)
- ⚠️ on Windows 23 tests error with `PermissionError: WinError 32` (openpyxl keeps the temp workbook
  open while `TemporaryDirectory` deletes it); CI runs on Linux, so not addressed here

### Task 1: Authenticate the Telegram webhook and stop binding teachers by typed name

**Files:**
- Modify: `notifications/views.py`
- Modify: `admin_panel/settings.py`
- Create: `notifications/management/commands/set_telegram_webhook.py`
- Modify: `notifications/tests/` (webhook tests)
- Modify: `.env.example`, `.env.production.example`
- ➕ Create: `admin_panel/env_checks.py` (startup check, testable without importing settings)
- ➕ Modify: `notifications/services.py` (`set_telegram_webhook`), `docs/migration_runbook.md`

- [x] write failing tests: a POST without or with a wrong `X-Telegram-Bot-Api-Secret-Token` gets 403 and
      changes nothing; an unknown chat typing an unlinked teacher's name does not bind it
      (`notifications/tests/test_webhook_auth.py`; before the fix: 200 and `registered_by_name`)
- [x] add `TELEGRAM_WEBHOOK_SECRET` and `TELEGRAM_WEBHOOK_URL`; reject requests whose header does not
      match (`hmac.compare_digest`); refuse to start in production with a bot token but no secret
      (`ImproperlyConfigured` from settings; with no secret configured the webhook refuses every call)
- [x] remove the bind-by-typed-name branch (`notifications/views.py:307-338`) and change the `/start`
      reply without a token (`:273-279`), which still asks for a name, to "use the personal link from
      the administrator"
- [x] add `set_telegram_webhook` calling `setWebhook` with `TELEGRAM_WEBHOOK_URL` and the secret
- [x] write tests for the command (Telegram API mocked) and for deep-link registration still working
      (`notifications/tests/test_set_telegram_webhook.py`; existing webhook tests now send the header)
- [x] run tests - must pass before next task: 986 tests OK on SQLite and Postgres

### Task 2: Treat a selection that resolves to no class as an error, and store the raw selection

**Files:**
- Modify: `pipeline/parent_reports.py`
- Modify: `pipeline/forms.py` (`ParentReportsForm`)
- Modify: `pipeline/tests/`

- [x] write failing test: parallel 4 + a class of parallel 5 enqueues a run whose class list is empty and the
      runner sends to every class (`params.get("class_codes") or None`, `pipeline/parent_reports.py:463`)
- [x] make `class_codes_for` distinguish "nothing chosen" (`None`) from "chosen, nothing matched" (`[]`)
      and pass `class_codes` through to the runner unchanged
- [x] make `enqueue` raise and the form show "the selection matches no class" when an explicit
      selection resolves to nothing
- [x] store `selected_class_codes` and `parallels` (raw form input) in `params_json` next to the resolved
      `class_codes`, for Task 5
- [x] write tests for the form error, for `None` still meaning all classes, and for the stored selection
- [x] run tests - must pass before next task

### Task 3: One parent-report send at a time

**Files:**
- Modify: `pipeline/parent_reports.py`
- Modify: `pipeline/views.py`
- Modify: `admin_panel/settings.py`
- Modify: `pipeline/tests/`

- [x] write failing test: with a send run already `PENDING`, a second `enqueue(JOB_TYPE_SEND, ...)`
      creates another active run
- [x] in `enqueue` for `JOB_TYPE_SEND`, inside one `transaction.atomic()`: lock the school year row (shared by
      all its modules) with `select_for_update`, look for a send run `PENDING`/`RUNNING` younger than
      `PARENT_SEND_ACTIVE_TIMEOUT_MINUTES`, raise a dedicated error if one exists, else create the run
- [x] an older active send run counts as orphaned: mark it `FAILED` "abandoned" in the same transaction
      (today's thread runs never leave `PENDING`, so any existing database can have such runs)
- [x] show the refusal in the view with a link to the active run; a test-address send is refused too
      while a real mailing runs, on purpose
- [x] write tests for refusal, for an orphaned run being failed and not blocking, and for a send allowed
      after the previous one finished
- [x] run tests - must pass before next task

### Task 4: Claim each letter before contacting SMTP

**Files:**
- Modify: `notifications/models.py`
- Create: `notifications/migrations/00xx_notificationevent_email_claim.py`
- Modify: `pipeline/parent_reports.py` (send loop around lines 343-394, `_already_sent`)
- Modify: `pipeline/tests/`, `notifications/tests/`

- [x] write failing test: with a PENDING claim already present for a family (the second runner,
      simulated), the runner still sends that family's letter
- [x] add `Status.PENDING` and the partial unique constraint on `payload_hash` for
      `channel="email", status="pending"` (no data migration: there are no pending rows today)
- [x] replace check-then-insert with: claim in a savepoint (`IntegrityError` -> skip) -> unless `resend`,
      skip and delete the claim when a SENT row exists for the key -> SMTP -> update the claim to `SENT`;
      to `ERROR` with the message on SMTP failure
- [x] test-address runs claim the real family's key too and move the claim to `SKIPPED` after sending to
      the test address (`parent_reports.py:384-394`), which releases it
- [x] `resend=True` skips only keys already `SENT` in the same `job_run` (a redelivered resend run)
- [x] a send run marked abandoned (Task 3) moves its PENDING claims to `ERROR`, so a crash does not block
      those families forever; at most the one in-flight letter can go out twice
- [x] write tests for claim, skip on existing claim, skip on existing SENT, SMTP failure -> `ERROR`,
      test address -> `SKIPPED`, resend, and Telegram events with repeated hashes still being created
- [x] run tests - must pass before next task

### Task 5: Rebuild the parent-reports form from the displayed run

**Files:**
- Modify: `pipeline/views.py` (`parent_reports`, around line 294)
- Modify: `pipeline/tests/`

- [x] write failing test: after a check of module 2 for one class, the GET page's form is module 1,
      all classes, empty test address
- [x] initialise `ParentReportsForm` from the displayed run's `params_json` (module,
      `selected_class_codes`, `parallels`, test address, resend); runs created before Task 2 fall back to
      the module only
- [x] write tests for a check run, a test-address send, "send selected" keeping the test address, and a
      pre-Task-2 run
- [x] run tests - must pass before next task

### Review round after Tasks 1-5 (revmux `tasks1-5-fixes/01-initial`)

- [x] a send run that fails in its thread releases its PENDING claims; a new send also releases claims of
      any run that is no longer active (a family was blocked for good otherwise)
- [x] a run the sweep has failed stops before its next student and keeps its FAILED status
- [x] `PARENT_SEND_ACTIVE_TIMEOUT_MINUTES` defaults to 360, as planned (was 120)
- [x] the startup error explains a missing webhook secret correctly (the bot receives nothing)
- [x] "send selected" is disabled for a run of a module the form cannot select (another school year)
- [x] a stored class or parallel that is no longer among the choices (inactive, or spelt differently
      in the roster) stays as a ticked box, so the run resolves case-insensitively to an active class or
      to none and is refused instead of going to every class (pre-existing; round 02 widened it)
- [x] round 02: the liveness check also runs after the loop, so a run swept on its last student keeps
      FAILED

### Task 6: Build module reports from the selected module's register

**Files:**
- Modify: `pipeline/module_review_reports.py` (around lines 300-305)
- Modify: `pipeline/student_review_reports.py` (`run_prepare_student_review_reports_job`, lines 145-158)
- Modify: `pipeline/tests/`

- [x] write failing test: with registers for modules 1 and 2, generating module 1 reports downloads
      module 2's workbook (global `ClassSheetLink`)
- [x] resolve each class's workbook through `ClassRegister` for the selected module and pass that to the
      child job instead of a `class_sheet_link_id`; a class without a register for the module is skipped
      and reported, never filled from another module
- [x] write tests for both modules and for the missing-register case
- [x] run tests - must pass before next task

### Task 7: Never deactivate parent contacts of a class with critical import issues

**Files:**
- Modify: `school_years/imports/parent_contact_sync.py` (around lines 122-124)
- Modify: `school_years/tests/`

- [x] write failing test: workbook with a valid row for one class and a row without a student name for a second class
      deactivates every contact of the second class
- [x] collect classes with critical issues from the parse issues themselves, not only from parsed rows,
      and exclude them from deactivation, comparing with `comparison_key` on both sides
- [x] write tests for a class with only invalid rows, for case/spacing differences in class codes, and
      for normal deactivation still working
- [x] run tests - must pass before next task

### Task 8: Add Celery with a Redis broker and a generic job task

**Files:**
- Modify: `requirements.txt` (`celery[redis]>=5.4`)
- Create: `admin_panel/celery.py`
- Modify: `admin_panel/__init__.py`, `admin_panel/settings.py`
- Create: `jobs/tasks.py`
- Modify: `docker-compose.server.yml`, `docker-compose.prod.yml`, `docker-compose.yml`
- ~~Modify: `.github/workflows/ci.yml` (eager mode env)~~ not needed: tests call `run_job` directly and patch
  `delay`, so CI needs neither a broker nor eager mode
- Create: `jobs/tests/test_tasks.py`

- [x] write failing tests for `run_job(job_run_id)`: it claims only a `PENDING` run atomically, records
      the worker marker, runs the registered adapter, leaves the runner's final status in place, fails the
      run on an exception, and does nothing for a run that is not `PENDING`
- [x] add the Celery app (`task_acks_late`, `worker_prefetch_multiplier=1`, broker visibility timeout,
      eager mode from env and when `DEBUG` without a broker) and the explicit registry
- [x] add `queue_job(job_run)`: `transaction.on_commit(lambda: run_job.delay(...))`; on publish failure
      mark the run `FAILED` "queue unavailable" and log
- [x] on `worker_ready`, fail runs still `RUNNING` with this worker's hostname and turn their `PENDING`
      email claims into `ERROR` "interrupted, may or may not have been sent"; show those on the run page
- [x] add `redis` and `worker` services as described in Technical Details
- [x] write tests for the registry, unknown job types, publish failure, the hostname-scoped sweep (runs
      without a marker or of another host untouched) and interrupted claims
- [x] run tests - must pass before next task

### Task 9: Run parent-report check and send through Celery

**Files:**
- Modify: `pipeline/parent_reports.py` (`enqueue`, `_run_in_thread`)
- Modify: `jobs/tasks.py` (registry)
- Modify: `pipeline/tests/`

- [x] write failing test: `enqueue` starts no thread and queues `run_job` with the run id
- [x] add adapters for check and send that rebuild arguments from `params_json`; `enqueue` calls
      `queue_job` inside the Task 3 transaction
- [x] remove `_run_in_thread`; failure handling lives in `run_job`
- [x] write tests that running the same send run twice sends each letter once
- [x] run tests - must pass before next task

### Task 10: Move the remaining thread jobs to Celery

**Files:**
- Modify: `pipeline/ai_criteria_review.py`, `pipeline/module_pdf_reports.py`,
  `pipeline/module_pdf_scan.py`, `pipeline/module_review_reports.py`,
  `pipeline/student_review_reports.py`, `validation/descriptor_criteria_fill.py`
- Modify: `validation/descriptor_criteria_scheduler.py`
- Modify: `jobs/tasks.py` (registry), matching tests

- [x] write failing tests per module asserting the job is queued, not run in a thread
- [x] add an adapter per job (keeping each job's own meaning of an empty class list) and replace
      `threading.Thread(...)` with `queue_job`; remove now-unused `close_old_connections` wrappers
- [x] scheduler: create the run and queue it instead of running it inline; compute `next_run_at` from
      the start time and rely on its existing overlap retry; keep its timeout sweep, which is the only one
      that also fails stale `PENDING` runs
- [x] write tests for each job's success and failure path through `run_job` and for the scheduler timing
- [x] AI review, fill check and student reports keep their own failure result shape (their pages read it);
      a scheduled check records `last_finished_at` from the worker; the scheduler container gets the broker URL
- [x] run tests - must pass before next task

### Task 11: Take long Google and OpenAI work out of HTTP requests

**Files:**
- Modify: `jobs/views.py` (around lines 349-351), `journal_links/views.py` (around lines 432, 441-446, 537)
- Modify: `notifications/views.py` (teacher recheck on the "done" reply)
- Modify: `validation/job_runner.py` (`run_check_missing_data_job`, `run_validation_job`)
- Modify: `jobs/tasks.py` (registry), matching tests

- [x] write failing tests: the missing-data check, link validation and grade value check run inside the
      request; the webhook runs `run_teacher_recheck_job` before answering Telegram
- [x] for each: create a `PENDING` run, `queue_job`, redirect to the run page (webhook: answer 200 at once)
- [x] leave `run_access_preflight` (`google_integration/views.py:54`) in the request if it stays a few
      calls; record the decision here
      Decision: kept in the request. It makes one Drive or Sheets call per configured URL of the year (a
      handful), and the page needs the answer to show it.
- [x] runners that rewrite a claimed run's params keep the worker marker (`jobs.services.with_worker_marker`,
      `start_run`); AI review, fill check and student reports dropped it since Task 10
- [x] the grade-value page shows a running check and refreshes until it finishes
- [x] write tests for the redirects, the job results (Telegram/Google/OpenAI mocked) and a repeated
      Telegram update not queuing a second recheck
- [x] run tests - must pass before next task

### Task 12: Make register generation recover from a half-configured copy

**Files:**
- Modify: `school_years/register_generation.py` (around lines 211-215)
- Modify: `school_years/tests/`

- [x] write failing test: a Sheets error after `drive.copy_file` leaves a copy that the next attempt
      reports as `exists` and never completes or attaches
- [x] on failure after the copy, delete it with the Drive client's existing `trash_file`; before
      copying, look for and trash a leftover copy that was never attached (covers a killed worker)
      A leftover is an existing file with the prototype sheet still in it and no register for the class;
      a finished journal (no prototype) is never trashed, it may hold teachers' work
- [x] write tests for the failure cleanup, the leftover cleanup and the normal path
- [x] run tests - must pass before next task

### Review round after Tasks 6-12 (revmux `tasks6-12/01-initial`)

- [x] `jobs.tasks.fail_stale_runs` fails any queued run PENDING/RUNNING for longer than
      `JOB_STALE_AFTER_MINUTES` (360) and releases its claims; the scheduler loop runs it every tick
      (a killed pool process or a lost message left runs active for ever)
- [x] a teacher recheck active for more than 30 minutes no longer swallows the next confirmation
- [x] `run_job` retries a database error while claiming instead of losing the message
- [x] an empty env flag means "not set" (`CELERY_TASK_ALWAYS_EAGER=` from `.env.example` turned eager
      mode off and every local job failed "queue unavailable")
- [x] module reports report a ticked class missing from the roster instead of dropping it
- [x] the grade page shows a failed check instead of "all grades readable"
- [x] one `release_claims` and one prefix constant for released letter claims; recheck feedback lives in
      `notifications/recheck.py` (no import from views)
- [x] register generation also treats a URL-only register or an active legacy link as attached; attaching
      writes both rows in one transaction
- [x] tests: attached journal with the prototype is kept; every params-rewriting runner keeps the marker
- [x] round 02: the grade page renders a failed check without an error key (was HTTP 500); a recheck counts
      as stuck only when RUNNING for 30 minutes since its claim (`worker.claimed_at`), never while it waits
      in the queue; the sweep keeps the longer parent-send and fill-check timeouts; claim retries span
      about an hour
- [x] pre-existing, moved to Deliberately left: Telegram `update_id` is not stored, so a resend after a finished recheck
      or two simultaneous deliveries can run it twice (needs a model with a unique constraint)

### Task 13: Turn Google token refresh failures into "Reconnect Google"

**Files:**
- Modify: `google_integration/credentials.py` (lines 72-108)
- Modify: `google_integration/tests/`

- [x] write failing test: an expired/revoked refresh token raises `RefreshError` out of `build_clients`
      and the view returns 500
- [x] wrap file load and refresh; raise `GoogleIntegrationError(CATEGORY_INVALID_CONFIG, ...,
      user_message="Reconnect Google")` for `RefreshError`, `TransportError` and a malformed token file
      Decision: `TransportError` is `CATEGORY_NETWORK` ("try again later") and does not mark the token
      refused - Google was out of reach, reconnecting would not help
- [x] write the refreshed token atomically (temp file in the same directory + `os.replace`), since web,
      scheduler and worker refresh it in parallel
- [x] make the status screen report the connection as broken in that case
      Via a `<token>.broken` file beside the token (shared volume, no Google call); a successful refresh
      or a new OAuth connection removes it
- [x] write tests for the preflight/import views showing the message instead of 500 and for the atomic write
- [x] run tests - must pass before next task

### Task 14: One Google credential path for every caller

**Files:**
- Modify: `validation/job_runner.py` (lines 37-145)
- Modify: `pipeline/services_upload.py`, `pipeline/services_pdf.py` (lines 73-74),
  `pipeline/services_download.py`, `validation/descriptor_criteria_report.py`
- Modify: `pipeline/job_runner.py` (single home of `_collect_links`)
- Modify: matching tests

- [x] write failing tests: `GOOGLE_ACCESS_MODE=service_account` fails every workbook fetch; a `/app/...`
      token path outside Docker is not remapped
- [x] remove the local access-mode parser; use `google_integration.credentials.get_access_mode()` and
      `build_credentials()`, download through `AuthorizedSession` for `oauth_owner` and `service_account`
- [x] delete the duplicate `fetch_workbook_for_link` and import `_collect_links` from `pipeline/job_runner.py`
- [x] replace the other `from_authorized_user_file` copies with `build_credentials(scopes)`
      All of them use the default scopes (drive + spreadsheets): the OAuth token is granted exactly those,
      and asking a refresh for a narrower set is not worth the risk. Journal reading without
      `GOOGLE_ACCESS_MODE` now defaults to `oauth_owner`, like the rest of the app (both env templates set it)
- [x] write tests for all three access modes and for the path mapping
- [x] run tests - must pass before next task

### Task 15: Keep paid AI results when a later row fails

**Files:**
- Modify: `pipeline/job_runner.py` (lines 102-187)
- Modify: `pipeline/tests/`

- [x] write failing test: a DB error on the last criterion rolls back every earlier AI verdict and event
- [x] call OpenAI outside the transaction and wrap only each row's upsert and log in `atomic()`
- [x] write tests for partial failure keeping earlier rows and for the error being reported per row
      `rows_failed` in the result and a PARTIAL status; the AI review and the teacher recheck were checked:
      they call OpenAI outside any transaction already
- [x] run tests - must pass before next task

### Task 16: Fail closed on production configuration

**Files:**
- Modify: `admin_panel/settings.py`
- Modify: `deploy/Caddyfile`, `docker-compose.prod.yml`
- Modify: `.env.example`, `.env.production.example`, `README.md`
- Modify: settings tests (create if absent)

- [x] write failing test: with `DEBUG` off and no `DJANGO_SECRET_KEY`, settings load with the public dev key
- [x] default `DEBUG` to False when `DJANGO_DEBUG` is missing (`settings.py:28`) and raise
      `ImproperlyConfigured` when `DEBUG` is off and the key is unset or the dev default
- [x] give the prod Caddyfile the real site address and publish 443, or drop `docker-compose.prod.yml`
      if `docker-compose.server.yml` is the only deploy path (decide and record here)
      Decision: removed `docker-compose.prod.yml` and `deploy/Caddyfile`; `docker-compose.server.yml` (host
      Caddy) is the only deploy path, and the deployment guide says so
- [x] set `PDF_CONVERT_MODE=local` in both templates; document SMTP (`SMTP_HOST`, `SMTP_PORT`,
      `SMTP_TIMEOUT`, `SMTP_SEND_PAUSE`) as the parent-report mail settings, not legacy
- [x] document `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_WEBHOOK_URL`, `CELERY_BROKER_URL`,
      `PARENT_SEND_ACTIVE_TIMEOUT_MINUTES`; set `DJANGO_DEBUG=True` explicitly in `.env.example`
      The placeholder `change-me` counts as unset; `.env.example` leaves the key empty, DEBUG runs on the
      dev key. `JOB_STALE_AFTER_MINUTES` documented too
- [x] run tests - must pass before next task

### Task 17: Remove dead and bypassing code

**Files:**
- Delete: `pipeline/full_pipeline_runner.py`, `pipeline/tests/test_full_pipeline_runner.py`
- Delete: `pipeline/management/commands/send_parent_reports.py`, `pipeline/parent_reports_job_runner.py`,
  `pipeline/services_parent_reports.py` and their tests (after the check below)

- [x] confirm `run_full_pipeline` has no callers; `jobs/views.py:309` `run_full_pipeline_view` is already
      a stub that only shows a warning and stays, so old links keep answering
- [x] confirm the legacy `send_parent_reports` command path is unused (it reads reports from disk and
      sends with its own hash, bypassing Tasks 3-4); delete it, or route it through the claim if it is used
      Confirmed: only tests and docs referred to them. `docx_job_runner` and `services_pdf` stay, used by
      the `generate_docx_reports` and `convert_docx_to_pdf` commands; the `send_parent_reports` label stays
      for old runs in the history
- [x] run tests - must pass before next task

### Task 18: Verify acceptance criteria
- [x] verify every finding in the review record is fixed or listed under "Deliberately left"
      All 15 findings and 13 extra items of `full-review/01-initial` map to Tasks 0-17; the pre-existing
      Telegram `update_id` item is listed under Deliberately left
- [x] verify edge cases: empty selections, resend, test address, worker restart mid-mailing, Redis down
      Tests cover the first three. On a local `docker-compose.server.yml` stack (db, redis, web, worker,
      scheduler): a queued job ran in the worker; restarting the worker failed its run and marked the
      in-flight letter as interrupted; with Redis stopped, queueing failed the run "queue unavailable" in
      8 s; the scheduler failed a lost PENDING run on its next tick
- [x] run full test suite: `python manage.py test` (SQLite and the Postgres CI job)
- [x] run `python manage.py check --deploy` with production-like env
      Added `DJANGO_SECURE_HSTS_SECONDS` (default 0). Left as warnings on purpose: W008 (Caddy redirects to
      HTTPS; a Django redirect behind it would loop), W005/W021 (HSTS for subdomains and preload are hard
      to undo and the school's subdomains are unknown)
- [x] re-run revmux on the changed code (`git diff 936d5d7...HEAD`, profile `final`) and fix what it finds
      `review-fixes-final/01-final`: no findings in the plan's changes. One pre-existing major fixed here:
      the missing-data check said "everything filled" and SUCCESS when no journal could be read; it now lists
      unread journals, never sends the all-clear while one is unread, and ends FAILED/PARTIAL. The grade
      page no longer says "all grades readable" when some classes could not be checked

### Task 19: [Final] Update documentation
- [x] update README.md: Redis/worker services, new env variables, webhook registration command, eager
      mode for local development
- [x] update `docs/deployment_guide.md` and `docs/technical_overview.md` for the job queue and the
      "a merge during a mailing interrupts it" rule
- [x] add an ADR for moving background jobs to Celery (`docs/adr/ADR-002-...`)
- [x] move this plan to `docs/plans/completed/`

## Deliberately left
- Automatic resume of an interrupted mailing: an interrupted run is FAILED, in-flight letters are marked
  for a human to check, and the admin presses send again; dedupe makes that safe.
- A separate Celery queue for mail.
- Storing Telegram `update_id` with a unique constraint (pre-existing): a resend after a finished
  recheck, or two simultaneous deliveries, can run a recheck twice. Needs a model and a migration.

## Post-Completion
*Items requiring manual intervention or external systems - no checkboxes, informational only*

No server is deployed today. The deployment items below are for when one is; until then the manual
verification runs on a local `docker compose` setup.

**When deploying Task 1 (future):**
- generate `TELEGRAM_WEBHOOK_SECRET`, put it and `TELEGRAM_WEBHOOK_URL` in the production `.env`; deploy;
  run `python manage.py set_telegram_webhook` in the `web` container right away (updates get 403 until
  then; Telegram retries them)
- check the bound teacher chats for any bound by typed name that look wrong; unbind them

**When deploying Task 3 (future):**
- look at the database for parent-report runs stuck in `PENDING`/`RUNNING` from the thread era; Task 3
  fails ones older than the timeout on the next send, but check none is actually running

**When deploying Tasks 8-11 (future):**
- if the `Deploy` workflow is enabled again, every push to `main` deploys: merge when no mailing is
  running; a deploy during a mailing interrupts it (worker `stop_grace_period` 2 minutes)
- confirm `redis` and `worker` containers are healthy and a test check run finishes
- watch the first real mailing in the logs and on the run page

**Manual verification (local `docker compose`):**
- parent reports: a test-address send, a "send selected", a parallel + class mismatch
- Google: revoke the token in the Google account and confirm the screens say "Reconnect Google"
- register generation: one class end to end on a test school year
