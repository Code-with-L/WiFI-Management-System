"""A Redis lock so overlapping runs of the same task skip instead of piling up.

The schedule runs most of these jobs every minute, and a run can legitimately
take longer than that (reconcile talks to Safaricom over HTTP). Without a lock a
slow run and the next tick would execute the same sweep concurrently: duplicated
work, duplicated disconnect packets, and for the accounting ingest two writers
racing on the checkpoint.

`cache.add()` is the whole implementation. It is a single atomic SETNX on Redis
and an atomic dict operation on locmem, which is all either backend needs.
"""

import logging
from contextlib import contextmanager

from django.core.cache import cache

from . import conf

log = logging.getLogger(__name__)

PREFIX = "jobs:lock:"


@contextmanager
def task_lock(name, ttl=None):
    """Yield True when the lock was taken, False when another run holds it.

    The lock is released when the block exits, but the TTL is what actually
    protects the schedule: a worker killed with SIGKILL never runs the finally
    block, and the key expires on its own instead of blocking the job forever.
    """
    if conf.DISABLE_LOCKS:
        yield True
        return

    key = f"{PREFIX}{name}"
    ttl = ttl or conf.LOCK_TTL_SECONDS
    acquired = bool(cache.add(key, "1", ttl))
    if not acquired:
        log.info("job=%s skipped: another run holds the lock", name)
        yield False
        return
    try:
        yield True
    finally:
        cache.delete(key)


def is_locked(name):
    """True when a run of this task currently holds the lock."""
    return cache.get(f"{PREFIX}{name}") is not None
