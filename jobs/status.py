"""Per-task run status, kept in the cache for the dashboard and the alerts.

The dashboard needs "last successful run per task" and the reconcile alert needs a
consecutive-failure count. Both are small, ephemeral and read on nearly every
dashboard page load, so the cache is the right home: no extra table, and a stale
key simply reads as "never ran", which is the truth we want to show.
"""

import logging
from datetime import datetime

from django.core.cache import cache
from django.utils import timezone

from . import conf

log = logging.getLogger(__name__)

LAST_RUN_PREFIX = "jobs:last_run:"
LAST_ERROR_PREFIX = "jobs:last_error:"
FAILURE_PREFIX = "jobs:failures:"

# Every scheduled task, in the order the dashboard lists them. A task missing
# from the cache shows as "never" rather than disappearing from the panel.
SCHEDULED_TASKS = (
    "jobs.reconcile_pending_payments",
    "jobs.expire_vouchers",
    "jobs.ingest_radius_accounting",
    "jobs.close_stale_sessions",
    "jobs.cleanup",
    "jobs.alert_manual_review",
    "jobs.healthcheck_heartbeat",
)


def record_success(task_name):
    """Mark a successful run and clear the consecutive-failure count."""
    now = timezone.now().isoformat()
    cache.set(f"{LAST_RUN_PREFIX}{task_name}", now, None)
    cache.delete(f"{LAST_ERROR_PREFIX}{task_name}")
    cache.delete(f"{FAILURE_PREFIX}{task_name}")


def record_failure(task_name, error):
    """Record a failed run and return the new consecutive-failure count."""
    message = f"{type(error).__name__}: {error}"[:500]
    cache.set(f"{LAST_ERROR_PREFIX}{task_name}", message, None)
    cache.set(f"{LAST_RUN_PREFIX}{task_name}", timezone.now().isoformat(), None)
    key = f"{FAILURE_PREFIX}{task_name}"
    count = consecutive_failures(task_name) + 1
    cache.set(key, count, None)
    return count


def consecutive_failures(task_name):
    return int(cache.get(f"{FAILURE_PREFIX}{task_name}") or 0)


def read_heartbeat():
    """Aware datetime of the last heartbeat write, or None if never.

    Read this *before* writing the new one if the gap matters: writing first
    would always report a gap of zero.
    """
    return _parse(cache.get(conf.HEARTBEAT_CACHE_KEY))


def write_heartbeat():
    """Stamp the heartbeat and return the previous stamp (or None)."""
    previous = read_heartbeat()
    cache.set(conf.HEARTBEAT_CACHE_KEY, timezone.now().isoformat(), None)
    return previous


def last_success(task_name):
    """Aware datetime of the last successful run, or None if never."""
    return _parse(cache.get(f"{LAST_RUN_PREFIX}{task_name}"))


def last_error(task_name):
    return cache.get(f"{LAST_ERROR_PREFIX}{task_name}")


def _parse(raw):
    """Turn a cached ISO string back into an aware datetime, or None."""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed
