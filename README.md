# School Journal

[![CI](https://github.com/ArtemChibisov/school-journal/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ArtemChibisov/school-journal/actions/workflows/ci.yml)

## Env

Проект работает только через переменные окружения. Для локального запуска:

1. Скопируйте шаблон:
   ```bash
   cp .env.example .env
   ```
2. Заполните `.env` реальными значениями (токены, ключи, пути к Google credentials, SMTP и т.п.).
3. Не коммитьте `.env` и credential-файлы (`.gitignore` уже настроен).

### Ключевые переменные

- Django: `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `TZ`. `DJANGO_DEBUG` defaults to off; with it off the app does not start without a real `DJANGO_SECRET_KEY`
- Telegram: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_WEBHOOK_URL`, `ADMIN_LOG_CHAT_ID`
- Background jobs (Celery + Redis): `CELERY_BROKER_URL`, `CELERY_TASK_ALWAYS_EAGER`, `JOB_STALE_AFTER_MINUTES`
- OpenAI: `OPENAI_API_KEY`, `OPENAI_CRITERIA_MODEL`
- Google: `GOOGLE_ACCESS_MODE`, `GOOGLE_OAUTH_CLIENT_SECRET_PATH`, `GOOGLE_OAUTH_TOKEN_PATH`, `GOOGLE_SERVICE_ACCOUNT_JSON_PATH`, `GOOGLE_REVIEW_FOLDER_ID`, `GOOGLE_REVIEW_FOLDER_MAP`
- Parent-report mail (SMTP): `SMTP_HOST`, `SMTP_PORT`, `SMTP_LOGIN`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_TIMEOUT`, `SMTP_SEND_PAUSE`, `PARENT_SEND_ACTIVE_TIMEOUT_MINUTES`
- EduPage (legacy scripts): `EDUPAGE_USERNAME`, `EDUPAGE_PASSWORD`, `EDUPAGE_SCHOOL`, `EDUPAGE_*`

См. полный перечень и дефолты в `.env.example`.

Для закрытых Google Sheets используйте `GOOGLE_ACCESS_MODE=oauth_owner`, положите OAuth client secret в `creds/google/client_secret.json`, затем на странице `Классы и таблицы` нажмите `Подключить Google`. Redirect URI должен быть добавлен в Google Cloud OAuth client; локально это обычно `http://127.0.0.1:8000/links/google/oauth/callback/`.

## Healthcheck и мониторинг ошибок

- `GET /healthz` — быстрый liveness-check, всегда отвечает `{"status":"ok"}` при работающем Django.
- `GET /readyz` — расширенный readiness-check:
  - проверка доступности БД (`SELECT 1`);
  - проверка обязательных env из `CRITICAL_ENV_VARS` (через запятую).
  - при проблемах возвращает `503` и `{"status":"degraded","checks":...}`.

### Где смотреть ошибки

- Общий лог приложения: `APP_LOG_FILE` (по умолчанию `logs/app.log`) — уровни INFO/WARNING/ERROR.
- Канал ошибок job/pipeline/telegram/validation: `APP_JOB_ERROR_LOG_FILE` (по умолчанию `logs/jobs_errors.log`) — только ERROR.
- Sentry подключается только через env:
  - `SENTRY_DSN`
  - `SENTRY_ENVIRONMENT`
  - `SENTRY_TRACES_SAMPLE_RATE`

### Как быстро проверить

```bash
curl -sS http://127.0.0.1:8000/healthz
curl -sS http://127.0.0.1:8000/readyz
tail -n 100 logs/app.log
tail -n 100 logs/jobs_errors.log
```


```

## Docker / deploy

1. Подготовьте env и креды:
   ```bash
   cp .env.example .env
   mkdir -p creds
   # поместите JSON-файлы Google credentials в ./creds
   ```
2. Запуск:
   ```bash
   docker compose up --build
   ```

Что происходит при старте контейнера:
- `python manage.py migrate --noinput`
- `python manage.py collectstatic --noinput`
- запуск `gunicorn admin_panel.wsgi:application`

Хранилища в compose:
- `static_data` → `/app/staticfiles`
- `media_data` → `/app/media`
- `logs_data` → `/app/logs`
- `./creds` → `/app/creds` (OAuth callback writes `rt.json` here)

Быстрые проверки:
```bash
curl -sS http://127.0.0.1:8000/healthz

docker compose exec web python manage.py build_criteria_table --all-active
```

### Background jobs (Celery + Redis)

Every long job (checks, reports, the parent mailing, AI review, imports) is a `JobRun` queued to
Celery and run by the `worker` service; the web request only creates the run and redirects to it.
See `docs/adr/ADR-002-background-jobs-on-celery.md`.

- **Local development**: leave `CELERY_BROKER_URL` empty with `DJANGO_DEBUG=True` and jobs run
  eagerly, inside the request; no Redis needed. The single-container `docker-compose.yml` does the same.
- **Server**: `docker-compose.server.yml` runs `redis`, `worker` and `scheduler` next to `web`.
  The scheduler queues the timed fill check and fails queued runs nothing will finish
  (`JOB_STALE_AFTER_MINUTES`). A worker that restarts fails the runs it had taken; letters that
  were in flight are listed on the parent-reports page as "may or may not have gone".
- **A deploy during a mailing interrupts it.** Merge or redeploy when no mailing is running.

### Telegram webhook

Set `TELEGRAM_WEBHOOK_SECRET` and `TELEGRAM_WEBHOOK_URL`, deploy, then register the webhook with
its secret:

```bash
docker compose -f docker-compose.server.yml exec web python manage.py set_telegram_webhook
```

Updates without the secret header get 403. Teachers bind their chat only through the invite link.
