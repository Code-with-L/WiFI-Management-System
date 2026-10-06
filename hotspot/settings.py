"""Django settings for the hotspot project.

Everything here is configured through environment variables (see `.env.example`).
Missing required variables raise immediately so the app never boots with an
insecure default.
"""

import os
import sys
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
                    # Exposes `business` (the per-install BusinessProfile) to
                    # every template: portal, invoices, dashboard and admin.
                    "core.context_processors.business",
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
# Cache / sessions + Celery broker — Redis
# ---------------------------------------------------------------------------
# Redis holds live staff and customer sessions, every rate-limit counter, the
# Celery broker and the Daraja OAuth token. It was previously reachable with no
# password at all: anything that could open a socket on the Docker bridge could
# read and rewrite all of it. So a password is required outside DEBUG.
#
# The password is injected into the URLs rather than being pasted into REDIS_URL
# by hand, which keeps one secret in one env var and means the cache and the
# broker cannot drift apart.
REDIS_PASSWORD = env("REDIS_PASSWORD", "")
INSECURE_PLACEHOLDER_REDIS_PASSWORD = "change-me"


def redis_url_with_password(url, password):
    """Return `url` with `password` as the credential, unless it has one already.

    An explicit credential in the URL always wins, so an operator who prefers to
    put the whole URL in the environment is not overridden. That also makes this
    idempotent, which matters because CELERY_BROKER_URL is derived from the
    already-credentialed REDIS_URL and would otherwise get a second password
    glued onto the front.
    """
    prefix = "redis://"
    if not password or not url.startswith(prefix):
        return url
    rest = url[len(prefix):]
    # Already carries a credential: "redis://:secret@host" or
    # "redis://user:secret@host". Both contain "@" before the first "/".
    host_and_db, slash, _database = rest.partition("/")
    if not host_and_db or "@" in host_and_db:
        return url
    return f"{prefix}:{password}@{rest}"


REDIS_URL = redis_url_with_password(
    env("REDIS_URL", "redis://redis:6379/0"), REDIS_PASSWORD
)


def redis_url_with_db(url, db):
    """Return `url` pointed at logical database `db`.

    Used to keep the test suite off the database the running containers use.
    """
    if not url.startswith("redis://"):
        return url
    head, slash, _existing = url.rpartition("/")
    if not slash or not head:
        return url
    return f"{head}/{db}"


# The test suite gets its own logical Redis database, and this is not optional.
#
# Roughly 45 tests call `cache.clear()`, which is FLUSHDB: it wipes every key in
# the database it is pointed at. Against the live database that logs out every
# staff and customer session and clears the job anti-overlap locks, so two
# overlapping runs of the same sweep become possible. It also explains an
# intermittent health-check failure, where the live worker's one-per-minute
# heartbeat landed between a test's `cache.delete()` and its assertion.
#
# A separate database is not a perfect isolation boundary -- it is the same
# Redis server -- but it removes the cross-talk, and `cache.clear()` inside a
# test can no longer disturb a running install.
_RUNNING_TESTS = any("test" in arg for arg in sys.argv[:1]) or (
    len(sys.argv) > 1 and "test" in sys.argv[1]
)
if _RUNNING_TESTS:
    REDIS_URL = redis_url_with_db(REDIS_URL, env_int("TEST_REDIS_DB", 15))

if not DEBUG:
    if not REDIS_PASSWORD:
        raise RuntimeError(
            "REDIS_PASSWORD must be set when DJANGO_DEBUG is off. Redis holds live "
            "sessions, rate-limit counters and the Celery broker; without a "
            "password anything able to reach it on the Docker network can rewrite "
            "all three. Generate one with: "
            'python -c "import secrets; print(secrets.token_urlsafe(24))"'
        )
    if REDIS_PASSWORD == INSECURE_PLACEHOLDER_REDIS_PASSWORD:
        raise RuntimeError(
            "REDIS_PASSWORD is still the placeholder from .env.example. Replace it "
            'with: python -c "import secrets; print(secrets.token_urlsafe(24))"'
        )
    if len(REDIS_PASSWORD) < 16:
        raise RuntimeError(
            "REDIS_PASSWORD must be at least 16 characters. "
            'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(24))"'
        )

# ---------------------------------------------------------------------------
# Redis memory policy
# ---------------------------------------------------------------------------
# Redis is capped so a flood of rate-limit keys or session rows cannot grow
# without bound until the host runs out of memory (which takes down every page
# at once, because SessionMiddleware needs Redis on every request).
#
# `noeviction` is the policy on purpose, and the tradeoff is worth stating
# plainly:
#
#   noeviction   when the cap is reached Redis refuses writes instead of
#                discarding anything. Queued Celery tasks on db 1 are never
#                silently dropped, which matters because the payment
#                reconciliation and expiry sweeps are what stop customers
#                keeping bandwidth they have not paid for. The cost is that the
#                cache on db 0 starts returning errors, so new sign-ins and
#                rate-limit counters fail loudly while the site is already
#                under abnormal load.
#
#   allkeys-lru  would keep memory bounded and the site responsive, but it
#                evicts indiscriminately across BOTH databases, so it can throw
#                away a queued payment reconciliation, or a live admin session,
#                or the rate-limit counter that is currently protecting you. A
#                quietly dropped money-moving job is far worse than a loud
#                failure.
#
# So: noeviction, plus an alert on Redis memory. If the cache is genuinely full
# in production, raise REDIS_MAXMEMORY rather than relaxing the policy. To
# reclaim space safely, the retention job (jobs.retention) prunes radacct and
# SessionLog, which is where the unbounded growth actually comes from.
REDIS_MAXMEMORY = env("REDIS_MAXMEMORY", "256mb")
REDIS_MAXMEMORY_POLICY = env("REDIS_MAXMEMORY_POLICY", "noeviction")

# ---------------------------------------------------------------------------
# Trusted proxies - controls where the client IP comes from
# ---------------------------------------------------------------------------
# Empty by default, which is correct for the shipped compose stack: gunicorn is
# reached directly, so `X-Forwarded-For` is whatever the caller typed and must
# be ignored. Every IP-keyed rate limit and the optional M-Pesa callback
# allowlist derive their address from this.
#
# When you put nginx/Caddy/Traefik in front, add the proxy's own address here,
# e.g. DJANGO_TRUSTED_PROXY_IPS=172.29.0.1. Only then is a client-IP header read,
# and only for requests that actually arrived from that peer.
#
# CIDR blocks are accepted as well as bare addresses, so a whole Docker bridge
# can be listed: DJANGO_TRUSTED_PROXY_IPS=172.29.0.0/24. Without that, pinning
# the bridge subnet and then having to name 254 gateway addresses would be a
# strong incentive to leave this empty.
#
# The pairing that matters: this list must be set exactly when a proxy IS in
# front, and left empty exactly when one is not. Both mistakes are real:
#   empty with a proxy in front  -> every request appears to come from the
#                                   proxy, so the per-IP rate limits collapse
#                                   into one shared bucket. On a hotspot, where
#                                   every customer already shares one public
#                                   address, that means the limit applies to the
#                                   whole shop rather than to one caller.
#   populated with no proxy      -> the client-IP header becomes attacker-
#                                   controlled again and any client can forge a
#                                   new bucket per request.
# core.checks warns at startup when DEBUG is off and this is empty, because
# "I put a proxy in front and forgot this" is the common and dangerous case.
TRUSTED_PROXY_IPS = env_list("DJANGO_TRUSTED_PROXY_IPS")

# Which header carries the real client address, when there is a proxy:
#
#   x_forwarded_for    default. nginx, Caddy, Traefik, HAProxy.
#   cf_connecting_ip   Cloudflare, for a tunnel in front of nginx.
#   remote_addr        trust no header at all; use the socket peer.
#
# Read only for requests whose peer is in TRUSTED_PROXY_IPS above, so this
# setting never widens the trust boundary by itself. For x_forwarded_for, core.net
# uses the rightmost entry that is NOT a trusted proxy -- see the module docstring
# for why the leftmost entry is forgeable and must not be used.
#
# An unrecognised value falls back to remote_addr rather than raising: a typo
# must not take the site down, and remote_addr trusts nothing.
CLIENT_IP_HEADER = env("DJANGO_CLIENT_IP_HEADER", "x_forwarded_for")

# Report the resolved client address in /healthz. Off by default: it hands the
# connecting address to anyone who can reach that endpoint. Turn it on when a
# shop reports customers being blocked and you need to know whether the limiter
# sees one address (the site's NAT, correctly) or one address because the proxy
# is missing from TRUSTED_PROXY_IPS or is not setting the header.
CLIENT_IP_DEBUG = env_bool("DJANGO_CLIENT_IP_DEBUG", False)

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
# FLUSHDB on the cache cannot discard queued tasks (and vice versa). The
# password is injected the same way as for the cache, so one env var covers both.
CELERY_BROKER_URL = redis_url_with_password(
    env("CELERY_BROKER_URL", REDIS_URL.rsplit("/", 1)[0] + "/1"), REDIS_PASSWORD
)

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
# Branding - what this install calls itself
# ---------------------------------------------------------------------------
# Defaults for the BusinessProfile singleton, used to seed the row on first run
# and as a fallback if the row is ever absent. Edit them in the admin; changing
# them here only affects a fresh install.
BRANDING_PRIMARY_COLOUR = env("BRANDING_PRIMARY_COLOUR", "#146b3a")
BRANDING_CURRENCY_LABEL = env("BRANDING_CURRENCY_LABEL", "KES")
BRANDING_WELCOME_EN = env("BRANDING_WELCOME_EN", "")
BRANDING_WELCOME_SW = env("BRANDING_WELCOME_SW", "")

# Public hostname of this install. Used to build the Buy button on the router's
# hotspot login page and as the origin in the printed setup instructions.
PORTAL_DOMAIN = env("PORTAL_DOMAIN", "")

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

# Uploaded media (business logos). Kept out of STATIC_ROOT on purpose: STATIC_ROOT
# is emptied and refilled by `collectstatic` on every container start, so a logo
# placed there would be deleted on the next deploy.
MEDIA_URL = "media/"
MEDIA_ROOT = env("DJANGO_MEDIA_ROOT", str(BASE_DIR / "media"))

# Logo upload ceiling, enforced by core.branding.validate_logo_size. An operator
# uploading a 20 MB phone photo is the failure this prevents.
BRANDING_LOGO_MAX_BYTES = env_int("BRANDING_LOGO_MAX_BYTES", 512 * 1024)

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

# Where gunicorn listens INSIDE its container, and the debugging error pages
# Django renders. `ALLOWED_HOSTS` is the real host-header allowlist and is set
# above; `INTERNAL_IPS` only widens tracebacks to those addresses, so listing the
# proxy here does not let a client with a forged X-Forwarded-For see internals.
INTERNAL_IPS = ["127.0.0.1", "::1"]

# Gunicorn's bind address, used by entrypoint.sh. The container-side default is
# 0.0.0.0 and that is deliberate: Docker publishes a port by forwarding to the
# container's network interface, so a gunicorn bound to 127.0.0.1 inside the
# container is unreachable through a published port and the site simply 502s.
#
# The control that actually keeps gunicorn off the internet is
# GUNICORN_BIND_HOST in docker-compose.yml, which binds the HOST side of the
# published port to loopback by default. Together:
#
#   container 0.0.0.0:8000   reachable from the Docker network and from the
#                            host's loopback publication
#   host 127.0.0.1:8000      NOT reachable from the LAN or the internet, so only
#                            nginx on this host can reach it
#
# Set GUNICORN_BIND_HOST=0.0.0.0 for local development where you want to reach
# the site from another machine on your LAN. Never in production.
GUNICORN_BIND = env("GUNICORN_BIND", f"0.0.0.0:{env_int('GUNICORN_PORT', 8000)}")
GUNICORN_BIND_HOST = env("GUNICORN_BIND_HOST", "127.0.0.1")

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

# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------
# THE SHAPE OF THIS, AND WHY
#
# Every hotspot has exactly one public IP. Every customer on that hotspot reaches
# the portal through the site's own NAT, so `client_ip()` returns the SAME address
# for all of them. A per-IP limit is therefore not a per-customer limit: it is a
# per-shop limit, and every customer behind it shares one bucket.
#
# With the old defaults (10 per IP per 60s on both purchase paths) the eleventh
# purchase in a single minute at the whole shop was rejected with a bare 429 --
# for a customer who had bought once and done nothing wrong. The login and redeem
# lockouts were worse: 5 failed attempts from the shop's own address locked out
# *every* customer for 15 minutes, and anyone could cause that deliberately by
# failing five logins.
#
# So the per-IP numbers below are deliberately generous: sized for roughly 100
# customers behind one address, each doing the handful of requests a purchase
# takes. They are a backstop against a runaway script, not the primary control.
#
# THE PRIMARY CONTROLS ARE THE PER-PHONE AND PER-VOUCHER LIMITS, and those stay
# strict. They key on the thing being protected rather than on where the request
# came from, so one customer hammering cannot affect anyone else -- which is
# exactly the property a shared IP cannot provide. The per-IP limit also cannot
# simply be deleted: an attacker spraying 40 *different* handset numbers from one
# address never touches a per-phone bucket, and only the IP limit stops that from
# burning Daraja quota and sending unsolicited STK prompts to strangers.
#
# The defaults are sized for ~100 customers on one NAT. If you run a much larger
# site, raise *_PER_IP rather than weakening the per-phone or per-voucher limits.

# The portal purchase page and the JSON API are separate code paths to the same
# wallet, and both fire real STK pushes.
PAYMENT_RATE_LIMIT_PER_IP = env_int("PAYMENT_RATE_LIMIT_PER_IP", 200)
PAYMENT_RATE_LIMIT_IP_WINDOW_SECONDS = env_int("PAYMENT_RATE_LIMIT_IP_WINDOW_SECONDS", 60)
PAYMENT_RATE_LIMIT_PER_PHONE = env_int("PAYMENT_RATE_LIMIT_PER_PHONE", 3)
PAYMENT_RATE_LIMIT_PHONE_WINDOW_SECONDS = env_int(
    "PAYMENT_RATE_LIMIT_PHONE_WINDOW_SECONDS", 120
)

PURCHASE_RATE_LIMIT_PER_IP = env_int("PURCHASE_RATE_LIMIT_PER_IP", 200)
PURCHASE_RATE_LIMIT_IP_WINDOW_SECONDS = env_int(
    "PURCHASE_RATE_LIMIT_IP_WINDOW_SECONDS", 60
)
PURCHASE_RATE_LIMIT_PER_PHONE = env_int("PURCHASE_RATE_LIMIT_PER_PHONE", 3)
PURCHASE_RATE_LIMIT_PHONE_WINDOW_SECONDS = env_int(
    "PURCHASE_RATE_LIMIT_PHONE_WINDOW_SECONDS", 120
)

# Wrong-credential lockouts: portal login, voucher redeem and payment recovery.
#
# These count FAILED attempts, and they used to allow only 5 per IP. On a shared
# hotspot address that is a shop-wide lockout waiting to happen, and a cheap
# denial of service against a named competitor: five wrong passwords from inside
# the shop locks out every customer for a quarter of an hour.
#
# The per-IP numbers are now scaled to the same ~100 customers, and the per-phone
# and per-code limits below are what actually stops guessing. Per-code matters
# most here: it was missing entirely, so a voucher code could be retried from a
# fresh address forever. Now one code, retried from anywhere, runs out of tries.
LOGIN_MAX_ATTEMPTS = env_int("LOGIN_MAX_ATTEMPTS", 5)
LOGIN_LOCKOUT_SECONDS = env_int("LOGIN_LOCKOUT_SECONDS", 900)
LOGIN_MAX_ATTEMPTS_PER_IP = env_int("LOGIN_MAX_ATTEMPTS_PER_IP", 60)
LOGIN_LOCKOUT_SECONDS_PER_IP = env_int("LOGIN_LOCKOUT_SECONDS_PER_IP", 900)

# Voucher redeem, keyed on the code being tried as well as on IP and customer.
REDEEM_MAX_ATTEMPTS_PER_IP = env_int("REDEEM_MAX_ATTEMPTS_PER_IP", 60)
REDEEM_LOCKOUT_SECONDS_PER_IP = env_int("REDEEM_LOCKOUT_SECONDS_PER_IP", 900)
REDEEM_MAX_ATTEMPTS_PER_CODE = env_int("REDEEM_MAX_ATTEMPTS_PER_CODE", 5)
REDEEM_LOCKOUT_SECONDS_PER_CODE = env_int("REDEEM_LOCKOUT_SECONDS_PER_CODE", 900)

# Payment recovery, which reveals whether a receipt belongs to a number.
RECOVER_MAX_ATTEMPTS_PER_IP = env_int("RECOVER_MAX_ATTEMPTS_PER_IP", 60)
RECOVER_LOCKOUT_SECONDS_PER_IP = env_int("RECOVER_LOCKOUT_SECONDS_PER_IP", 900)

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