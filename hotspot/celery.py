"""Celery application.

The worker and beat processes both start here:

    celery -A hotspot worker -l info
    celery -A hotspot beat   -l info --scheduler django_celery_beat.schedulers:DatabaseScheduler

The schedule itself lives in the database (django-celery_beat) and is seeded by
the `jobs` data migration, so it is editable in the admin.
"""

import os

from celery import Celery
from celery.signals import setup_logging

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "hotspot.settings")

# Django settings are imported before the Celery app is built, and this is the
# part that actually matters. See the comment above LEGACY_ENV_VARS below.
from django.conf import settings  # noqa: E402

# Celery honours a set of legacy uppercase environment variables -- the
# CELERY_BROKER_URL, CELERY_RESULT_BACKEND, CELERY_CACHE_BACKEND family -- and
# those take precedence over the Django settings source. It resolves them lazily,
# so they win no matter when the app is configured.
#
# That matters here because .env contains CELERY_BROKER_URL=redis://redis:6379/1
# deliberately *without* a password: hotspot/settings.py is what injects
# REDIS_PASSWORD into it, so there is one secret in one env var and the cache and
# the broker cannot drift apart. Celery never saw the injected value. It used the
# passwordless one straight from the environment, and the worker could not reach
# Redis:
#
#   consumer: Cannot connect to redis://redis:6379/1: HELLO must be called with
#   the client already authenticated
#
# The worker retried forever, so the container's own healthcheck went unhealthy,
# and with it every scheduled job: voucher expiry, M-Pesa reconciliation, RADIUS
# sync, the retention sweep. The site itself kept serving, because the cache URL
# *is* read from Django settings. Found by running two tenants for real.
#
# Assigning app.conf.broker_url from settings does not fix it. Verified in the
# container against Celery 5.6.3: the assignment is overridden by the env fallback
# on the next access, before and after forcing the pending config to materialise.
# The variable has to leave the environment.
#
# Popped only after `from django.conf import settings` above has run, because
# settings reads CELERY_BROKER_URL from the environment to derive it. Removing it
# first would silently fall back to the cache URL and the broker and the cache
# would end up on the same database.
LEGACY_ENV_VARS = (
    "CELERY_BROKER_URL",
    "CELERY_RESULT_BACKEND",
    "CELERY_CACHE_BACKEND",
)
for _name in LEGACY_ENV_VARS:
    os.environ.pop(_name, None)

app = Celery("hotspot")

# All Celery configuration lives in Django settings under the CELERY_ prefix.
app.config_from_object("django.conf:settings", namespace="CELERY")

# Belt and braces. With the legacy variables gone, settings is already the single
# source of truth, but assigning explicitly means a future change to Celery's
# precedence rules cannot silently reintroduce the wrong broker.
app.conf.broker_url = settings.CELERY_BROKER_URL
if settings.CELERY_RESULT_BACKEND:
    app.conf.result_backend = settings.CELERY_RESULT_BACKEND

# Picks up jobs.tasks, where every shared_task is declared.
app.autodiscover_tasks()


@setup_logging.connect
def _django_logging(**_kwargs):
    """Use LOGGING from settings instead of Celery's own dictConfig."""
    from logging.config import dictConfig

    from django.conf import settings

    dictConfig(settings.LOGGING)


@app.task(bind=True, name="hotspot.debug_task")
def debug_task(self):
    """Trivial task, useful for confirming a worker is reachable."""
    return f"request: {self.request!r}"
