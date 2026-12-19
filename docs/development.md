# Development and operations

Everything the README leaves out: configuration, local and container runs, background jobs,
the Telegram webhook, health checks and logs. Deploying to a server is in
[deployment_guide.md](deployment_guide.md).

## Configuration

The app is configured only through environment variables.

```bash
cp .env.example .env
```

Fill `.env` with real values (tokens, keys, Google credential paths, SMTP). Never commit `.env`
or credential files; `.gitignore` already covers them. `.env.example` lists every variable with
its default.

Key groups:

- Django: `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `TZ`. `DJANGO_DEBUG`
  defaults to off, and with it off the app refuses to start without a real `DJANGO_SECRET_KEY`.
- Telegram: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_WEBHOOK_SECRET`,
  `TELEGRAM_WEBHOOK_URL`, `ADMIN_LOG_CHAT_ID`.
- Background jobs: `CELERY_BROKER_URL`, `CELERY_TASK_ALWAYS_EAGER`, `JOB_STALE_AFTER_MINUTES`.
- OpenAI: `OPENAI_API_KEY`, `OPENAI_CRITERIA_MODEL`.
- Google: `GOOGLE_ACCESS_MODE`, `GOOGLE_OAUTH_CLIENT_SECRET_PATH`, `GOOGLE_OAUTH_TOKEN_PATH`,
  `GOOGLE_SERVICE_ACCOUNT_JSON_PATH`, `GOOGLE_REVIEW_FOLDER_ID`, `GOOGLE_REVIEW_FOLDER_MAP`.
- Parent-report mail (SMTP): `SMTP_HOST`, `SMTP_PORT`, `SMTP_LOGIN`, `SMTP_PASSWORD`,
  `SMTP_FROM`, `SMTP_TIMEOUT`, `SMTP_SEND_PAUSE`, `PARENT_SEND_ACTIVE_TIMEOUT_MINUTES`.
- EduPage (legacy scripts): `EDUPAGE_USERNAME`, `EDUPAGE_PASSWORD`, `EDUPAGE_SCHOOL`, `EDUPAGE_*`.

For private Google Sheets use `GOOGLE_ACCESS_MODE=oauth_owner`, put the OAuth client secret in
`creds/google/client_secret.json`, then press "Connect Google" on the classes-and-sheets page.
The redirect URI must be registered on the Google Cloud OAuth client; locally it is usually
`http://127.0.0.1:8000/links/google/oauth/callback/`.

## Running in Docker

```bash
cp .env.example .env
mkdir -p creds   # put the Google credential JSON files here
docker compose up --build
```

On start the container runs `migrate --noinput`, `collectstatic --noinput`, then
`gunicorn admin_panel.wsgi:application`.

Volumes:

- `static_data` → `/app/staticfiles`
- `media_data` → `/app/media`
- `logs_data` → `/app/logs`
- `./creds` → `/app/creds` (the OAuth callback writes `rt.json` here)

```bash
curl -sS http://127.0.0.1:8000/healthz
docker compose exec web python manage.py build_criteria_table --all-active
```

## Tests

CI runs the whole suite on SQLite and on Postgres (`.github/workflows/ci.yml`):

```bash
python manage.py test
```

## Background jobs (Celery + Redis)

Every long job (checks, reports, the parent mailing, AI review, imports) is a `JobRun` queued to
Celery and run by the `worker` service; the web request only creates the run and redirects to it.
See [ADR-002](adr/ADR-002-background-jobs-on-celery.md).

- **Local development**: leave `CELERY_BROKER_URL` empty with `DJANGO_DEBUG=True` and jobs run
  eagerly, inside the request; no Redis needed. The single-container `docker-compose.yml` does
  the same.
- **Server**: `docker-compose.server.yml` runs `redis`, `worker` and `scheduler` next to `web`.
  The scheduler queues the timed fill check and fails queued runs nothing will finish
  (`JOB_STALE_AFTER_MINUTES`). A worker that restarts fails the runs it had taken; letters that
  were in flight are listed on the parent-reports page as "may or may not have gone".
- **A deploy during a mailing interrupts it.** Merge or redeploy when no mailing is running.

## Telegram webhook

Set `TELEGRAM_WEBHOOK_SECRET` and `TELEGRAM_WEBHOOK_URL`, deploy, then register the webhook with
its secret:

```bash
docker compose -f docker-compose.server.yml exec web python manage.py set_telegram_webhook
```

Updates without the secret header get 403. Teachers bind their chat only through the invite link.

## Health checks and error logs

- `GET /healthz` is a fast liveness check: `{"status":"ok"}` while Django is up.
- `GET /readyz` is a readiness check: database (`SELECT 1`) and the required variables listed in
  `CRITICAL_ENV_VARS` (comma-separated). On a problem it returns `503` and
  `{"status":"degraded","checks":...}`.

Logs:

- `APP_LOG_FILE` (default `logs/app.log`): the application log, INFO and above.
- `APP_JOB_ERROR_LOG_FILE` (default `logs/jobs_errors.log`): errors only, from jobs, the pipeline,
  Telegram and validation.
- Sentry is enabled only through `SENTRY_DSN`, `SENTRY_ENVIRONMENT`, `SENTRY_TRACES_SAMPLE_RATE`.

```bash
curl -sS http://127.0.0.1:8000/healthz
curl -sS http://127.0.0.1:8000/readyz
tail -n 100 logs/app.log
tail -n 100 logs/jobs_errors.log
```
