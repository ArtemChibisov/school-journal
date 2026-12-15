import os
from pathlib import Path
import importlib
from urllib.parse import parse_qs, unquote, urlparse

from django.core.exceptions import ImproperlyConfigured

from admin_panel.env_checks import DEV_SECRET_KEY, parse_env_flag, secret_key_problem, telegram_webhook_config_problem


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")

        if key and key not in os.environ:
            os.environ[key] = value


BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# Off unless asked for: a server that forgot DJANGO_DEBUG must not show tracebacks and settings.
DEBUG = parse_env_flag(os.getenv("DJANGO_DEBUG"), default=False)
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "") or (DEV_SECRET_KEY if DEBUG else "")
_secret_key_problem = secret_key_problem(debug=DEBUG, secret_key=SECRET_KEY)
if _secret_key_problem:
    raise ImproperlyConfigured(_secret_key_problem)
ALLOWED_HOSTS = [h.strip() for h in os.getenv("DJANGO_ALLOWED_HOSTS", "").split(",") if h.strip()]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "jobs",
    "validation",
    "journal_links",
    "pipeline",
    "webapp",
    "notifications",
    "school_years.apps.SchoolYearsConfig",
    "google_integration.apps.GoogleIntegrationConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "admin_panel.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "webapp.navigation.navigation",
            ],
        },
    },
]

WSGI_APPLICATION = "admin_panel.wsgi.application"


def env_bool(name: str, default: bool = False) -> bool:
    # Unset or empty means the default (admin_panel/env_checks.parse_env_flag).
    return parse_env_flag(os.getenv(name), default=default)


def database_from_url(database_url: str) -> dict:
    parsed = urlparse(database_url)
    scheme = parsed.scheme.lower()
    if scheme in {"postgres", "postgresql"}:
        config = {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": unquote(parsed.path.lstrip("/")),
            "USER": unquote(parsed.username or ""),
            "PASSWORD": unquote(parsed.password or ""),
            "HOST": parsed.hostname or "",
            "PORT": str(parsed.port or ""),
        }
        query = parse_qs(parsed.query)
        sslmode = (query.get("sslmode") or [""])[0]
        if sslmode:
            config["OPTIONS"] = {"sslmode": sslmode}
        return config

    if scheme == "sqlite":
        db_path = unquote(parsed.path or "")
        return {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": db_path or BASE_DIR / "db.sqlite3",
        }

    raise ValueError("DATABASE_URL supports only postgres/postgresql/sqlite schemes")


def build_database_config() -> dict:
    database_url = (os.getenv("DATABASE_URL") or "").strip()
    if database_url:
        return database_from_url(database_url)

    postgres_host = (os.getenv("POSTGRES_HOST") or "").strip()
    if postgres_host:
        return {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("POSTGRES_DB", "school_journal"),
            "USER": os.getenv("POSTGRES_USER", "school_journal"),
            "PASSWORD": os.getenv("POSTGRES_PASSWORD", ""),
            "HOST": postgres_host,
            "PORT": os.getenv("POSTGRES_PORT", "5432"),
        }

    return {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }


DATABASES = {"default": build_database_config()}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Django sends unauthenticated visitors to LOGIN_URL. The default /accounts/login/ had no
# route, so every protected page answered 404 instead of asking for credentials.
LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/accounts/login/"

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = Path(os.getenv("DJANGO_STATIC_ROOT", BASE_DIR / "staticfiles"))
MEDIA_URL = "/media/"
MEDIA_ROOT = Path(os.getenv("DJANGO_MEDIA_ROOT", BASE_DIR / "media"))
STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"
CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",")
    if origin.strip()
]
SECURE_SSL_REDIRECT = env_bool("DJANGO_SECURE_SSL_REDIRECT", False)
SESSION_COOKIE_SECURE = env_bool("DJANGO_SESSION_COOKIE_SECURE", SECURE_SSL_REDIRECT)
CSRF_COOKIE_SECURE = env_bool("DJANGO_CSRF_COOKIE_SECURE", SECURE_SSL_REDIRECT)
# HSTS makes browsers refuse plain HTTP for this host for that long; hard to take back, so it is
# off unless the operator sets it (start small, e.g. 3600, then a year once HTTPS is settled).
SECURE_HSTS_SECONDS = int((os.getenv("DJANGO_SECURE_HSTS_SECONDS") or "0").strip() or 0)

# Behind a TLS-terminating reverse proxy the app receives plain HTTP, so Django must be told
# to trust the proxy headers. Enable only when a trusted proxy sets them; otherwise a client
# could spoof X-Forwarded-Proto.
if env_bool("DJANGO_TRUST_PROXY_HEADERS", False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = True

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Email ----------------------------------------------------------------------------
# Reports to parents go out over SMTP, and until now nothing configured it: Django fell back
# to localhost:25, where nothing answers inside the container, so every send failed on the
# connection. The credentials were in the environment all along - only the legacy script read
# them.
#
# Values are stripped of surrounding quotes: a .env written as SMTP_LOGIN="info@school.ge"
# reaches the container with the quotes attached when Docker reads the file, and an address
# in quotes fails SMTP authentication in a way that reads like a wrong password.


def env_text(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip().strip('"').strip("'")


EMAIL_BACKEND = env_text("EMAIL_BACKEND") or "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = env_text("SMTP_HOST", "smtp.yandex.ru")
EMAIL_PORT = int(env_text("SMTP_PORT", "465") or 465)
EMAIL_HOST_USER = env_text("SMTP_LOGIN")
EMAIL_HOST_PASSWORD = env_text("SMTP_PASSWORD")
# 465 is SMTP over SSL, 587 is STARTTLS. Django refuses to have both set at once.
EMAIL_USE_SSL = EMAIL_PORT == 465
EMAIL_USE_TLS = EMAIL_PORT != 465
DEFAULT_FROM_EMAIL = env_text("SMTP_FROM") or EMAIL_HOST_USER
EMAIL_TIMEOUT = int(env_text("SMTP_TIMEOUT", "30") or 30)
# A pause between letters, inherited from the legacy mailer: several hundred reports in one
# run is exactly the shape of traffic a provider throttles.
EMAIL_SEND_PAUSE_SECONDS = float(env_text("SMTP_SEND_PAUSE", "2") or 2)
# Only one parent-report send runs at a time. A send still PENDING/RUNNING after this long is
# taken as abandoned (its worker died) and no longer blocks a new one.
PARENT_SEND_ACTIVE_TIMEOUT_MINUTES = int(env_text("PARENT_SEND_ACTIVE_TIMEOUT_MINUTES", "360") or 360)

# Celery (admin_panel/celery.py). Long jobs run in the `worker` container. Without a broker in
# DEBUG they run eagerly, inside the request, so a local run needs no Redis.
_CELERY_BROKER = env_text("CELERY_BROKER_URL")
CELERY_BROKER_URL = _CELERY_BROKER or "redis://redis:6379/0"
CELERY_TASK_ALWAYS_EAGER = env_bool("CELERY_TASK_ALWAYS_EAGER", DEBUG and not _CELERY_BROKER)
CELERY_TASK_IGNORE_RESULT = True
# A message is acknowledged after the task finishes, so a worker that dies mid-job leaves it to be
# redelivered; run_job then finds the run no longer PENDING and does nothing.
CELERY_TASK_ACKS_LATE = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
# Redis redelivers an unacknowledged message after this long. It must be longer than the
# longest job (a whole-school mailing), or a job still running would be delivered twice.
CELERY_BROKER_TRANSPORT_OPTIONS = {"visibility_timeout": 6 * 3600}
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
# A queued run still PENDING or RUNNING after this long is failed by the scheduler's sweep
# (jobs.tasks.fail_stale_runs). Longer than any real job, like the visibility timeout.
JOB_STALE_AFTER_MINUTES = int(env_text("JOB_STALE_AFTER_MINUTES", "360") or 360)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_BOT_USERNAME = os.getenv("TELEGRAM_BOT_USERNAME", "")
# Telegram sends this back in the X-Telegram-Bot-Api-Secret-Token header of every webhook call;
# `manage.py set_telegram_webhook` registers TELEGRAM_WEBHOOK_URL with it.
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
TELEGRAM_WEBHOOK_URL = os.getenv("TELEGRAM_WEBHOOK_URL", "").strip()

_telegram_problem = telegram_webhook_config_problem(
    debug=DEBUG, bot_token=TELEGRAM_BOT_TOKEN, secret=TELEGRAM_WEBHOOK_SECRET
)
if _telegram_problem:
    raise ImproperlyConfigured(_telegram_problem)
ADMIN_LOG_CHAT_ID = os.getenv("ADMIN_LOG_CHAT_ID", "")

LOG_FILE = Path(os.getenv("APP_LOG_FILE", BASE_DIR / "logs" / "app.log"))
JOB_ERRORS_LOG_FILE = Path(os.getenv("APP_JOB_ERROR_LOG_FILE", BASE_DIR / "logs" / "jobs_errors.log"))
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
JOB_ERRORS_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "%(asctime)s [%(levelname)s] %(name)s %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "admin_panel.logging_handlers.SafeStreamHandler",
            "formatter": "verbose",
        },
        "app_file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(LOG_FILE),
            # Without this the file is opened in the machine locale encoding, and on
            # Windows that is cp1252: any Cyrillic log line is then lost entirely.
            "encoding": "utf-8",
            "maxBytes": 5 * 1024 * 1024,
            "backupCount": 3,
            "level": "INFO",
            "formatter": "verbose",
        },
        "job_errors_file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(JOB_ERRORS_LOG_FILE),
            # Without this the file is opened in the machine locale encoding, and on
            # Windows that is cp1252: any Cyrillic log line is then lost entirely.
            "encoding": "utf-8",
            "maxBytes": 5 * 1024 * 1024,
            "backupCount": 5,
            "level": "ERROR",
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["console", "app_file"],
        "level": "INFO",
    },
    "loggers": {
        "jobs": {"handlers": ["console", "app_file", "job_errors_file"], "level": "INFO", "propagate": False},
        "pipeline": {"handlers": ["console", "app_file", "job_errors_file"], "level": "INFO", "propagate": False},
        "validation": {"handlers": ["console", "app_file", "job_errors_file"], "level": "INFO", "propagate": False},
        "notifications": {"handlers": ["console", "app_file", "job_errors_file"], "level": "INFO", "propagate": False},
        "google_integration": {"handlers": ["console", "app_file", "job_errors_file"], "level": "INFO", "propagate": False},
    },
}


def init_sentry() -> None:
    sentry_dsn = (os.getenv("SENTRY_DSN") or "").strip()
    if not sentry_dsn:
        return

    sentry_module_spec = importlib.util.find_spec("sentry_sdk")
    if sentry_module_spec is None:
        return

    sentry_sdk = importlib.import_module("sentry_sdk")
    django_integration = importlib.import_module("sentry_sdk.integrations.django").DjangoIntegration
    traces_sample_rate = float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.0"))
    sentry_environment = os.getenv("SENTRY_ENVIRONMENT", "production")

    sentry_sdk.init(
        dsn=sentry_dsn,
        environment=sentry_environment,
        traces_sample_rate=traces_sample_rate,
        integrations=[django_integration()],
        send_default_pii=False,
    )


init_sentry()
