# School Journal

[![CI](https://github.com/ArtemChibisov/school-journal/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ArtemChibisov/school-journal/actions/workflows/ci.yml)

An admin panel that runs a school's end-of-module reporting. Teachers keep grades in per-class
Google Sheets journals; the panel creates those journals, tracks who has not filled them in,
reminds teachers through a Telegram bot, checks that grades and criteria are readable, builds
DOCX/PDF progress reports, and mails each family its child's report.

Built with Django 5, PostgreSQL, Google Sheets and Drive APIs, the Telegram Bot API, OpenAI and
SMTP; long jobs run on Celery with Redis.

## What it does

One module, end to end:

1. **Create the module's journals**: copy the journal template for every class into Drive, one
   sheet per subject, filled with the class roster and teachers.
2. **Track filling**: report which teachers have empty cells, and remind them in Telegram.
3. **Check grades**: confirm every grade and assessment criterion can be read; an AI review flags
   vaguely worded criteria that cannot be assessed measurably.
4. **Build reports**: per-student DOCX for review, then PDF.
5. **Mail parents**: one letter per family, with a test mode that sends to a single address.

The [product guide](docs/product_guide.md) walks through each page (in Russian).

## Architecture

```mermaid
flowchart LR
    admin([School admin]) --> web[Django web]
    teacher([Teacher]) -- Telegram --> webhook[Webhook]
    webhook --> web
    web --> db[(PostgreSQL)]
    web -- queue --> redis[(Redis)]
    scheduler[Scheduler] -- queue --> redis
    redis --> worker[Celery worker]
    worker --> db
    worker --> google[Google Sheets / Drive]
    worker --> openai[OpenAI]
    worker --> smtp[SMTP]
    worker --> tg[Telegram Bot API]
```

The web request only records a job and returns; the worker does the slow work against external
services. Details: [technical overview](docs/technical_overview.md) (in Russian, with English
sections) and [ADR-002](docs/adr/ADR-002-background-jobs-on-celery.md).

## Engineering highlights

The interesting part is not the happy path but what happens when an external service, a user or
a deploy does something unexpected.

**Parent mail never goes to the wrong family, and never twice**
- Only one mailing runs at a time: starting one takes a row lock, so a double click or two admins
  cannot start a second.
- Each letter is claimed in the database before it is sent (a partial unique index on pending
  claims), so a retried or restarted mailing skips letters already sent.
- An empty class selection is rejected instead of silently meaning "all classes".
- The send form is rebuilt from the run on screen, so "send to the checked students" acts on that
  run's module and test address, not the form defaults.

**External services fail safely**
- Telegram webhook: accepts only requests carrying the secret registered with Telegram (compared
  in constant time, refused when unset); a chat binds to a teacher only through a personal invite
  link, never by a typed name.
- Telegram redelivers an update when the webhook is slow or restarting; each `update_id` is
  recorded in the same transaction as its handling, so a redelivery is handled once and an
  update whose handling failed is not lost.
- Google: one credential path for every call; a revoked refresh token becomes "reconnect Google"
  instead of a stack trace; the token file is replaced atomically because three processes share it.
- A journal copy whose setup failed halfway is moved to Drive's trash and recreated, rather than
  blocking every later attempt as "already exists".
- OpenAI is called outside database transactions and each result is saved on its own, so one
  failed row does not throw away answers already paid for.

**Silence is never reported as success**
- A check that could not read some journals says so and ends as failed or partial; it never sends
  "everything is filled in".
- An import with broken rows for a class leaves that class's parent contacts alone instead of
  deactivating all of them.

**Configuration fails closed**
- `DEBUG` defaults to off, and the app refuses to start in production with a missing or
  placeholder secret key, or with a Telegram bot but no webhook secret.

## How it was built

- **1,100+ tests**, run in CI on both SQLite and PostgreSQL; every fix above started as a failing
  test that reproduced the bug.
- **Multi-agent code review**: the whole codebase and each batch of fixes were reviewed by
  parallel Claude and Codex agents ([revmux](https://github.com/umputun/revmux)), and findings were
  verified before being fixed.
- **Written decisions**: architecture decision records in [docs/adr](docs/adr) and the executed
  [review-fixes plan](docs/plans/completed/20261210-review-fixes.md), with what was deliberately
  left out.

## Quick start

```bash
cp .env.example .env          # DJANGO_DEBUG=True, jobs run inside the request, no Redis needed
pip install -r school_journal-main/requirements.txt -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Or `docker compose up --build`. Configuration, tests, background jobs, the Telegram webhook and
logs are in [docs/development.md](docs/development.md); server deployment in
[docs/deployment_guide.md](docs/deployment_guide.md).
