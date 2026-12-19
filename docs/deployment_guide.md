# Production Deployment Guide

This guide describes manual HTTP deployment and GitHub Actions SSH deployment for the Docker Compose production stack. It does not cover HTTPS or server provisioning automation.

## Server Preparation

1. Provision a Linux server with inbound TCP port `80` open.
2. Install Docker Engine and the Docker Compose plugin.
3. Create a deploy directory, for example `/opt/school_journal`.
4. Keep production secrets outside git. Do not commit `.env.production`, credential JSON files, database dumps, or runtime logs.

## Clone Or Update The Repository

For a fresh server:

```bash
cd /opt
git clone <repository-url> school_journal
cd /opt/school_journal
```

For an existing checkout:

```bash
cd /opt/school_journal
git pull --ff-only
```

## Create `.env.production`

Copy the template and edit every placeholder:

```bash
cp .env.production.example .env.production
nano .env.production
```

Required changes:

- Set `DJANGO_SECRET_KEY` to a unique production secret.
- Set `DJANGO_ALLOWED_HOSTS` to the server IP or host.
- Set `DJANGO_CSRF_TRUSTED_ORIGINS` to `http://<SERVER_IP>` or the HTTP host.
- Replace `POSTGRES_PASSWORD` and the password inside `DATABASE_URL`.
- Fill Google, OpenAI, and Telegram values only if those features are used.

The production compose file also supports PostgreSQL settings through `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, and `POSTGRES_PORT`. `DATABASE_URL` takes precedence when present.

## Credentials Volume

The app mounts `/app/creds` as a persistent Docker volume named `creds_data`. If Google OAuth or service account access is used, place the credential files into that volume using a one-off container or another server-side copy process. Keep credential JSON files out of git.

Expected production paths:

- `/app/creds/google/client_secret.json`
- `/app/creds/google/rt.json`
- `/app/creds/service_account.json`

Descriptor/criteria Google report export rewrites an existing Google Spreadsheet after each check run. Configure the target URL in the admin panel at `Классы и таблицы` -> `Google-отчет`. The OAuth token used by the app must include Google Sheets write access. If the report update fails with insufficient scopes, recreate `rt.json` through the local Google OAuth flow and copy it into the production credentials volume again. See `docs/google_report.md`.

AI criteria review can also rewrite a separate Google Spreadsheet after each AI run. Configure it in the admin panel at `AI-вычитка критериев` -> `Google AI-отчет`. This report is separate from the descriptor/criteria/grades report and uses class sheets with AI verdicts and rewrite suggestions.

## Start Production Stack

Run Docker Compose with the explicit env file:

```bash
docker compose --env-file .env.production -f docker-compose.server.yml up -d --build
```

`docker-compose.server.yml` is the only deploy compose file. It has no reverse proxy of its own: the host's Caddy terminates TLS and forwards to `127.0.0.1:8090` (the block is in the file's header). The former `docker-compose.server.yml` with a bundled Caddy on port 80 only was removed: it had no TLS and no site address.

The stack starts:

- `db`: PostgreSQL with persistent `postgres_data`
- `web`: Django app behind Gunicorn
- `redis`: the Celery broker, not published outside the compose network
- `worker`: runs every background job (`celery -A admin_panel worker`); its fixed hostname lets it fail the runs it had taken when it restarts
- `scheduler`: queues the scheduled descriptor, criteria and grades check and fails queued runs nothing will finish

The `web` service waits for a healthy PostgreSQL service before starting.
The `scheduler` service uses the same image and credentials volume as `web`, but runs only `python manage.py run_descriptor_criteria_scheduler`. Startup migrations and static collection run in `web`; `scheduler` waits for healthy `web` and has `DJANGO_RUN_STARTUP_TASKS=0` to avoid concurrent migration attempts during deploy.

### Background jobs and deploys

All long jobs run in `worker` through `redis` (see `docs/adr/ADR-002-background-jobs-on-celery.md`).
`worker` has `stop_grace_period: 2m`, so the letter in flight can finish, but a mailing in progress is
interrupted by a deploy: its run is failed as `Interrupted` and the letters that were being sent are
listed on the parent-reports page. Deploy when no mailing is running, then send again; letters already
sent are skipped.

After the first deploy with Telegram enabled, register the webhook:

```bash
docker compose --env-file .env.production -f docker-compose.server.yml exec web python manage.py set_telegram_webhook
```

## Check Containers And Logs

```bash
docker compose --env-file .env.production -f docker-compose.server.yml ps
docker compose --env-file .env.production -f docker-compose.server.yml logs --tail=100 db
docker compose --env-file .env.production -f docker-compose.server.yml logs --tail=100 web
docker compose --env-file .env.production -f docker-compose.server.yml logs --tail=100 scheduler
docker compose --env-file .env.production -f docker-compose.server.yml logs --tail=100 worker
```

Expected state:

- `db` is healthy.
- `web` is healthy.
- `redis` is healthy.
- `worker` and `scheduler` are running.
- No migration, static collection, or startup errors appear in `web` logs.

If `web` fails with `exec: "/app/docker-entrypoint.sh": permission denied`, make sure `docker-entrypoint.sh` is executable in the git checkout, then rebuild the image.

## HTTP Smoke Check

Replace `<SERVER_IP>` with the server IP or HTTP host:

```bash
curl -I http://<SERVER_IP>/
curl -I http://<SERVER_IP>/links/
curl -I http://<SERVER_IP>/links/fill-check-report/
curl -I http://<SERVER_IP>/student-review-reports/
curl -I http://<SERVER_IP>/runs/
curl -sS http://<SERVER_IP>/healthz
curl -sS http://<SERVER_IP>/readyz
```

Expected results:

- `/`, `/links/`, `/links/fill-check-report/`, `/student-review-reports/`, and `/runs/` return HTTP success or an expected login/redirect response.
- `/healthz` returns `{"status":"ok"}`.
- `/readyz` returns `{"status":"ok", ...}` when database and critical env checks pass.

## Stop Or Restart

```bash
docker compose --env-file .env.production -f docker-compose.server.yml restart web worker scheduler
docker compose --env-file .env.production -f docker-compose.server.yml down
```

Do not remove Docker volumes during a normal restart. Removing `postgres_data` deletes the production database.

## Descriptor Criteria Scheduler

The app includes an optional worker for automatic descriptor, criteria, and grades completeness checks. It does not run AI and does not send Telegram notifications.

The worker command is:

```bash
python manage.py run_descriptor_criteria_scheduler
```

In Docker Compose it runs as the `scheduler` service and checks the database every `60` seconds. The admin panel controls whether it launches checks:

- Open `Классы и таблицы` -> `Проверить дескрипторы, критерии и оценки`.
- Enable or disable `Включить автопроверку`.
- Set `Интервал, минут`; the default is `30` minutes.
- Set `Таймаут зависшего запуска, минут`; the default is `120` minutes.
- `Запустить сейчас` starts one manual check even when the toggle is off.

The worker skips a scheduled run if another `descriptor_criteria_fill_check` job is still `pending` or `running`, so it does not create overlapping JobRun records. If an active check is older than the configured stale-run timeout, the worker marks that JobRun as `failed`, writes a `Descriptor/criteria fill check timed out` JobLog entry, and allows the next scheduled check to start. Scheduled JobRun records include `trigger=scheduled` in `params_json`; manual runs include `trigger=manual`.

The read-only UI report is available at `Отчет заполненности` or `/links/fill-check-report/`. It reads the latest or selected `descriptor_criteria_fill_check` JobRun, shows summary counters, problem sections, teacher grouping, and CSV export. Opening this report does not start a new check, does not run AI, and does not send Telegram notifications. The scheduled worker and Google Spreadsheet report continue to run separately.

Manual Telegram reminders can be sent from the same UI report with `Отправить напоминания преподавателям`. This action is manual only: the scheduler worker never sends these reminders by itself. Reminders read the selected `descriptor_criteria_fill_check` JobRun, create a separate `descriptor_fill_reminders` JobRun, and deduplicate identical payloads per source JobRun and teacher.

Before using manual reminders, configure:

- `TELEGRAM_BOT_TOKEN`
- `TeacherContact` records with active `chat_id` values matching `teacher_name`

## Student Review DOCX Reports

The `Отчеты на проверку` page (`/student-review-reports/`) prepares per-student DOCX reports manually. An admin selects an active class sheet, pastes a Google Drive folder URL, and enters the module number and module dates. The action creates a `prepare_student_review_reports` JobRun with `trigger=manual` and `output_format=docx`.

This workflow downloads only the selected active class sheet, generates one DOCX per student, and uploads those DOCX files directly into the chosen Drive folder. It does not create per-run subfolders. If a DOCX with the same name already exists in that folder, the existing Drive file is updated. Local temporary workbook/DOCX files are removed after upload.

Primary classes `0` through `3` use the primary-school assessment scale and skip the tutor page. Other classes use the middle/high-school scale and the existing subject-page logic.

This workflow does not generate PDF files, does not run AI, does not send Telegram messages, and does not send reports to parents. The OAuth token used by the app must include Google Drive upload access in addition to the sheet download access used by class links.

Check the worker on the server with:

```bash
docker compose --env-file .env.production -f docker-compose.server.yml ps scheduler
docker compose --env-file .env.production -f docker-compose.server.yml logs --tail=100 scheduler
```


## AI Criteria Review Report

The `AI-вычитка критериев` page runs a separate AI review workflow. It collects non-empty, non-numeric criteria from subject sheets, skips tutor/service sheets, sends one AI batch request per class, and writes results to `JobRun.result_json`.

The AI workflow requires the OpenAI environment used by the existing criteria pipeline, usually `OPENAI_API_KEY`. It does not send Telegram notifications.

Configure the Google target in the admin panel:

- Open `AI-вычитка критериев`.
- Open `Google AI-отчет`.
- Paste a separate Google Spreadsheet URL.
- Keep the target active.

The OAuth token used by the app must include Google Sheets write access. The exported spreadsheet contains `Summary`, `Problems`, `All criteria`, and one sheet per class. Summary timestamps use Tbilisi time in a human-readable format.

## GitHub Actions SSH Deploy

The `Deploy` workflow is CD only. It does not configure HTTPS, does not overwrite `.env.production`, and does not create or upload server secrets. It runs pre-deploy Django checks and tests, then deploys over SSH only when those checks pass.

Configure these GitHub repository secrets:

| Name | Purpose |
| --- | --- |
| `DEPLOY_HOST` | SSH host for the production server. |
| `DEPLOY_USER` | SSH user on the production server. |
| `DEPLOY_SSH_KEY` | Private SSH key that can access the server. |
| `DEPLOY_PORT` | Optional SSH port. Leave unset to use `22`. |

Configure these GitHub repository variables:

| Name | Current value |
| --- | --- |
| `DEPLOY_PATH` | `/home/deploy/school-journal` |
| `DEPLOY_COMPOSE_FILE` | `docker-compose.server.yml` |
| `DEPLOY_HEALTH_URL` | `http://195.54.178.243:16472/healthz` |

The `Deploy` workflow is disabled on GitHub while the project has no server (it is a portfolio project); `gh workflow enable Deploy` turns it back on once the secrets and variables above exist. It deploys the committed `docker-compose.server.yml` as is.

The deploy SSH user must be able to run `docker compose` on the server without an interactive password prompt. On Ubuntu this usually means adding the deploy user to the `docker` group and starting a new login session before running the workflow.

Automatic deploy runs on `push` to `main`. To run it manually, open GitHub Actions, select `Deploy`, then choose `Run workflow` on `main`.

During deploy, the workflow runs these server-side commands inside `DEPLOY_PATH`:

```bash
git fetch --all --prune
git checkout main
git pull --ff-only origin main
docker compose -f "$DEPLOY_COMPOSE_FILE" config --services
docker compose -f "$DEPLOY_COMPOSE_FILE" pull || true
docker compose -f "$DEPLOY_COMPOSE_FILE" up -d --build
docker compose -f "$DEPLOY_COMPOSE_FILE" ps
docker compose -f "$DEPLOY_COMPOSE_FILE" logs --tail=100 web
docker compose -f "$DEPLOY_COMPOSE_FILE" logs --tail=100 scheduler
```

After SSH deploy, the workflow checks `DEPLOY_HEALTH_URL` with `curl -fsS`. A failed health check fails the workflow.

Rollback is currently manual: SSH to the server, check out the previous known-good commit, and run `docker compose -f docker-compose.server.yml up -d --build`. Automated rollback is a future task.
