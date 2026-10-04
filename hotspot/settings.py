"""Django settings for the hotspot project.

Everything here is configured through environment variables (see `.env.example`).
Missing required variables raise immediately so the app never boots with an
insecure default.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def env(name, default=None, *, required=False):
    """Read a string environment variable."""
    value = os.environ.get(name, default)
    if required and not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def env_bool(name, default=False):
    """Read a boolean environment variable ("1", "true", "yes" are truthy).

    An empty or whitespace-only value is treated as *unset* and falls back to
    `default`. This matters: `.env.example` documents these keys as "leave empty
    to derive from DJANGO_DEBUG", and docker/env files routinely carry a bare
    `KEY=`. Treating that as `False` silently switched off Secure cookies, HSTS
    and SECURE_PROXY_SSL_HEADER in production while the file's own comment said
    the opposite.
    """
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name, default):
    """Read an integer environment variable."""
    return int(os.environ.get(name, default))


def env_float(name, default):
    """Read a float environment variable."""
    return float(os.environ.get(name, default))


def env_list(name, default=""):
    """Read a comma separated environment variable as a list."""
    raw = os.environ.get(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------
SECRET_KEY = env("DJANGO_SECRET_KEY", required=True)

# Refuse to boot with the value shipped in .env.example. Without this, a
# forgotten `cp .env.example .env` silently produces a publicly known key,
# which invalidates sessions and signed data.
INSECURE_PLACEHOLDER_SECRET = "change-me-to-a-long-random-string"
if SECRET_KEY == INSECURE_PLACEHOLDER_SECRET or len(SECRET_KEY) < 32:
    raise RuntimeError(
        "DJANGO_SECRET_KEY must be replaced with a long random value. Generate one "
        'with: python -c "import secrets; print(secrets.token_urlsafe(64))"'
    )

DEBUG = env_bool("DJANGO_DEBUG", False)
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1")
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Local apps
    "core",
    "packages",
    "customers",
    "vouchers",
    "payments",
    "sessions_log",
    "dashboard",
    "portal",
    # PeriodicTask/ClockedSchedule rows. Listed before `jobs` so the local app's
    # data migration can write the default schedule.
    "django_celery_beat",
    "jobs.apps.JobsConfig",
    # Billing. After jobs, because its M-Pesa receipt hook listens to payments
    # and must be registered once the app registry is ready.
    "billing.apps.BillingConfig",
    # FreeRADIUS tables + sync. Placed last: its ready() hooks post_save on
    # Voucher/Customer/Package and must not interfere with the apps above.
    "radius.apps.RadiusConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # WhiteNoise serves admin/static assets straight from gunicorn.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Logs the path with the M-Pesa callback secret and status token redacted,
    # because gunicorn's access log deliberately omits the path. See core/middleware.py.
    "core.middleware.RedactedRequestLogMiddleware",
    # Adds the portal's security response headers (no-op for other apps).
    "portal.middleware.PortalSecurityHeadersMiddleware",
]

ROOT_URLCONF = "hotspot.urls"
WSGI_APPLICATION = "hotspot.wsgi.application"
ASGI_APPLICATION = "hotspot.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                # Exposes `t` (translator) and `lang` to portal templates.
                "portal.context_processors.portal",
            ],
        },
    },
]

# ---------------------------------------------------------------------------
# Database — PostgreSQL 16
# ---------------------------------------------------------------------------
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("POSTGRES_DB", "hotspot"),
        "USER": env("POSTGRES_USER", "hotspot"),
        "PASSWORD": env("POSTGRES_PASSWORD", required=True),
        "HOST": env("POSTGRES_HOST", "db"),
        "PORT": env("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": env_int("POSTGRES_CONN_MAX_AGE", 60),
    }
}

# Same guard as SECRET_KEY above: refuse the placeholder that ships in
# `.env.example`, because `required=True` only rejects an *empty* value and a
# deployment that copies the example and forgets to edit it would otherwise run
# with a publicly known database password.
INSECURE_PLACEHOLDER_DB_PASSWORD = "change-me"
if DATABASES["default"]["PASSWORD"] == INSECURE_PLACEHOLDER_DB_PASSWORD:
    raise RuntimeError(
        "POSTGRES_PASSWORD must be replaced with a strong password. Generate one "
        'with: python -c "import secrets; print(secrets.token_urlsafe(24))"'
    )

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------------------
# Cache / sessions — Redis
# ---------------------------------------------------------------------------
REDIS_URL = env("REDIS_URL", "redis://redis:6379/0")

# ---------------------------------------------------------------------------
# Trusted proxies - controls where the client IP comes from
# ---------------------------------------------------------------------------
# Empty by default, which is correct for the shipped compose stack: gunicorn is
# reached directly, so `X-Forwarded-For` is whatever the caller typed and must
# be ignored. Every IP-keyed rate limit and the optional M-Pesa callback
# allowlist derive their address from this.
#
# When you put nginx/Caddy/Traefik in front, add the proxy's own address here,
# e.g. DJANGO_TRUSTED_PROXY_IPS=172.18.0.1. Only then is X-Forwarded-For read,
# and only for requests that actually arrived from that peer.
TRUSTED_PROXY_IPS = env_list("DJANGO_TRUSTED_PROXY_IPS")

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
    }
}

SESSION_ENGINE = "django.contrib.sessions.backends.cache"
SESSION_CACHE_ALIAS = "default"

# ---------------------------------------------------------------------------
# Celery - background jobs
# ---------------------------------------------------------------------------
# The broker lives on the same Redis but a different logical database, so a
# FLUSHDB on the cache cannot discard queued tasks (and vice versa).
CELERY_BROKER_URL = env("CELERY_BROKER_URL", REDIS_URL.rsplit("/", 1)[0] + "/1")

# No task stores its return value, so the result backend is off by default.
# Setting it (e.g. "django-db") is supported but pointless for these jobs.
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", "") or None

# django-celery-beat keeps PeriodicTask rows in the database, so the schedule is
# editable in the admin and survives a restart.
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
# Beat sleeps a full interval between ticks by default, which would make the
# one-minute jobs drift. Keep the loop short so schedules fire on the minute.
CELERY_BEAT_MAX_LOOP_INTERVAL = env_int("CELERY_BEAT_MAX_LOOP_INTERVAL", 5)

# Timezone comes from Django, which is configured further down; it is set
# explicitly here so Celery does not fall back to UTC when configured without
# django.setup(). See CELERY_TIMEZONE below.
CELERY_ENABLE_UTC = True

# A task is acknowledged after it finishes, so a worker that dies mid-task
# returns it to the queue. Every scheduled task here is idempotent, so this is
# safe and it removes a class of silent data loss.
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
# One message per worker at a time: these tasks are periodic sweeps, not a
# throughput workload, and prefetching would just pile up duplicates.
CELERY_WORKER_PREFETCH_MULTIPLIER = 1

# Hard ceiling per task. reconcile_pending_payments makes outbound HTTP calls to
# Safaricom, so it gets longer; the sweeps touch only the local database.
CELERY_TASK_TIME_LIMIT = env_int("CELERY_TASK_TIME_LIMIT", 300)
CELERY_TASK_SOFT_TIME_LIMIT = env_int("CELERY_TASK_SOFT_TIME_LIMIT", 240)

CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_WORKER_SEND_TASK_EVENTS = False
CELERY_TASK_DEFAULT_QUEUE = "default"

# Operator alerting. Both channels are optional and independent; with neither set
# the alert job logs a warning instead of sending anything.
ALERT_EMAIL_TO = env("ALERT_EMAIL_TO", "")
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "hotspot@localhost")

# ---------------------------------------------------------------------------
# Billing - what is printed on invoices and receipts
# ---------------------------------------------------------------------------
# Only the name is required. A missing address or KRA PIN must not stop a cashier
# printing a receipt, so billing.conf falls back to a sensible default.
BILLING_BUSINESS_NAME = env("BILLING_BUSINESS_NAME", "Wi-Fi Hotspot")
BILLING_ADDRESS = env("BILLING_ADDRESS", "")
BILLING_PHONE = env("BILLING_PHONE", "")
# Optional. Kenyan tax invoices quote the KRA PIN.
BILLING_KRA_PIN = env("BILLING_KRA_PIN", "")
BILLING_FOOTER_NOTE = env("BILLING_FOOTER_NOTE", "Thank you for your business.")

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "admin:login"
LOGIN_REDIRECT_URL = "dashboard:index"

# ---------------------------------------------------------------------------
# Internationalisation — Kenya
# ---------------------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = env("DJANGO_TIME_ZONE", "Africa/Nairobi")
USE_I18N = True
USE_TZ = True

# Beat's own timezone. Must match TIME_ZONE or the "03:00" cleanup would run at
# 06:00 East Africa time.
CELERY_TIMEZONE = TIME_ZONE

# ---------------------------------------------------------------------------
# Static files — collected at container start, served by WhiteNoise
# ---------------------------------------------------------------------------
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        # Compressed (gzip/brotli) but not hashed.
        #
        # The hashed variants (ManifestStaticFilesStorage) require collectstatic
        # to have already run: without a populated STATIC_ROOT every {% static %}
        # tag raises, which breaks management commands and the test suite on a
        # fresh checkout. Since there is no asset pipeline here that emits
        # fingerprinted filenames, hashed names would buy little. Switch to
        # whitenoise.storage.CompressedManifestStaticFilesStorage if a bundler
        # is added later.
        "BACKEND": "whitenoise.storage.CompressedStaticFilesStorage",
    },
}

# Serve directly from the staticfiles finders when STATIC_ROOT is empty, e.g.
# during `manage.py test` or before the first collectstatic run.
WHITENOISE_USE_FINDERS = True

# ---------------------------------------------------------------------------
# Security
# ---------------------------------------------------------------------------
# Production must run with DEBUG=False behind TLS. Local development over plain
# http:// cannot use "Secure" cookies, so the strict set can be switched off
# independently of DEBUG. Defaults to on whenever DEBUG is off.
SECURE_COOKIES = env_bool("DJANGO_SECURE_COOKIES", not DEBUG)
# Enable when the app is reached directly over HTTP. Leave off when a reverse
# proxy already redirects to HTTPS (the usual production setup).
SECURE_SSL_REDIRECT = env_bool("DJANGO_SECURE_SSL_REDIRECT", False)

if SECURE_COOKIES:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True

if not DEBUG:
    SECURE_CONTENT_TYPE_NOSNIFF = True
    X_FRAME_OPTIONS = "DENY"

# ---------------------------------------------------------------------------
# M-Pesa Daraja (STK Push / Lipa na M-Pesa Online)
#
# Credentials default to empty so the project still boots for local work and
# tests without a Daraja account. payments.daraja.DarajaClient refuses to make
# a call when they are missing, so the misconfiguration surfaces at the point of
# use instead of at import time.
# ---------------------------------------------------------------------------
MPESA_ENV = env("MPESA_ENV", "sandbox")  # "sandbox" or "production"
MPESA_CONSUMER_KEY = env("MPESA_CONSUMER_KEY", "")
MPESA_CONSUMER_SECRET = env("MPESA_CONSUMER_SECRET", "")
MPESA_SHORTCODE = env("MPESA_SHORTCODE", "")
MPESA_PASSKEY = env("MPESA_PASSKEY", "")
MPESA_TRANSACTION_TYPE = env("MPESA_TRANSACTION_TYPE", "CustomerPayBillOnline")
MPESA_ACCOUNT_REFERENCE = env("MPESA_ACCOUNT_REFERENCE", "HOTSPOT")
MPESA_TRANSACTION_DESC = env("MPESA_TRANSACTION_DESC", "WiFi Access")

# Public HTTPS base URL that Safaricom can reach (ngrok in development).
MPESA_CALLBACK_BASE_URL = env("MPESA_CALLBACK_BASE_URL", "")

# Long random token embedded in the callback URL path. Generate with:
#   python -c "import secrets; print(secrets.token_urlsafe(32))"
MPESA_CALLBACK_SECRET = env("MPESA_CALLBACK_SECRET", "")

# Optional source-IP allowlist for callbacks. Empty disables the check, because
# Safaricom publishes several ranges and changes them without notice.
MPESA_ALLOWED_CALLBACK_IPS = env_list("MPESA_ALLOWED_CALLBACK_IPS")

MPESA_TIMEOUT_SECONDS = env_int("MPESA_TIMEOUT_SECONDS", 15)
MPESA_MAX_RETRIES = env_int("MPESA_MAX_RETRIES", 3)
MPESA_BACKOFF_FACTOR = env_float("MPESA_BACKOFF_FACTOR", 1.5)

# Rate limiting for the public initiate-payment endpoint.
PAYMENT_RATE_LIMIT_PER_IP = env_int("PAYMENT_RATE_LIMIT_PER_IP", 10)
PAYMENT_RATE_LIMIT_IP_WINDOW_SECONDS = env_int("PAYMENT_RATE_LIMIT_IP_WINDOW_SECONDS", 60)
PAYMENT_RATE_LIMIT_PER_PHONE = env_int("PAYMENT_RATE_LIMIT_PER_PHONE", 3)
PAYMENT_RATE_LIMIT_PHONE_WINDOW_SECONDS = env_int(
    "PAYMENT_RATE_LIMIT_PHONE_WINDOW_SECONDS", 120
)

# The same limits for the portal's own purchase page, which is a separate code
# path to the JSON API and was previously unthrottled: it calls
# initiate_payment directly, so an unauthenticated visitor could fire unlimited
# STK pushes and spend the merchant's Daraja quota.
PURCHASE_RATE_LIMIT_PER_IP = env_int("PURCHASE_RATE_LIMIT_PER_IP", 10)
PURCHASE_RATE_LIMIT_IP_WINDOW_SECONDS = env_int(
    "PURCHASE_RATE_LIMIT_IP_WINDOW_SECONDS", 60
)
PURCHASE_RATE_LIMIT_PER_PHONE = env_int("PURCHASE_RATE_LIMIT_PER_PHONE", 3)
PURCHASE_RATE_LIMIT_PHONE_WINDOW_SECONDS = env_int(
    "PURCHASE_RATE_LIMIT_PHONE_WINDOW_SECONDS", 120
)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {"format": "[{levelname}] {asctime} {name}: {message}", "style": "{"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "simple"},
    },
    "root": {"handlers": ["console"], "level": env("DJANGO_LOG_LEVEL", "INFO")},
}