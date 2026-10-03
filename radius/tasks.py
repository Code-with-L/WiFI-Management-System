"""Celery-ready wrappers. Works without Celery installed (decorator becomes a no-op)."""
try:
    from celery import shared_task
except ImportError:  # pragma: no cover
    def shared_task(func=None, **_kwargs):
        return func if func is not None else (lambda f: f)

from . import accounting, services


@shared_task
def expire_radius_users_task():
    return services.expire_due_vouchers().__dict__


@shared_task
def sync_radius_all_task():
    return services.sync_all().__dict__


@shared_task
def ingest_radius_accounting_task():
    accounting.close_stale_sessions()
    ingest = accounting.ingest_accounting()
    enforced = services.enforce_data_limits()
    return {**ingest.__dict__, "limit_expired": enforced.expired_vouchers}
