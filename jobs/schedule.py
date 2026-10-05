"""The default schedule, in one place.

`jobs.migrations.0001_default_schedule` writes these rows into
django_celery_beat's PeriodicTask table on first deploy, and
`manage.py sync_celery_schedule` re-syncs them afterwards, so adding a job later
is a one-line change here plus a new migration.

Intervals follow the source data: the payment sweeps run every minute because a
stuck STK push is worth catching quickly, while housekeeping runs daily.
"""

# (task, crontab, human description shown in the admin)
SCHEDULE = (
    ("jobs.reconcile_pending_payments", "*/1 * * * *",
     "Ask Safaricom about pending STK pushes that never called back"),
    ("jobs.expire_vouchers", "*/1 * * * *",
     "Expire vouchers past expires_at, drop RADIUS rows, disconnect sessions"),
    ("jobs.ingest_radius_accounting", "*/1 * * * *",
     "Mirror radacct rows into SessionLog"),
    ("jobs.close_stale_sessions", "*/5 * * * *",
     "Close radacct sessions whose router stopped sending updates"),
    ("jobs.alert_manual_review", "*/5 * * * *",
     "Alert on payments needing manual review and on stuck pending payments"),
    ("jobs.healthcheck_heartbeat", "*/1 * * * *",
     "Write a heartbeat, and alert if Celery or the reconcile job is unhealthy"),
    ("jobs.cleanup", "0 3 * * *",
     "Prune RADIUS auth history and fail abandoned pending payments"),
    ("jobs.retention", "30 3 * * *",
     "Apply data-retention windows: drop old session rows, redact old callbacks"),
)


def as_celery_schedule():
    """The same schedule as a celery.schedules.crontab mapping."""
    from celery.schedules import crontab

    return {task: crontab(*fields(expression)) for task, expression, _ in SCHEDULE}


def fields(expression):
    """Split "*/5 * * * *" into crontab's five positional arguments.

    Values stay strings: celery.schedules.crontab accepts "*" and "*/1" and
    treats them as wildcards and steps, not numbers.
    """
    return tuple(expression.split())
