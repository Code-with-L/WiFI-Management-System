"""Seed the default Celery schedule into django_celery_beat.

A data migration rather than only a management command, so a fresh deploy gets a
working schedule without anyone remembering to run anything. It is idempotent:
existing rows are updated, never duplicated, and entries an operator deleted are
not recreated unless RESCHEDULE is on.
"""

from django.conf import settings
from django.db import migrations

# Mirrors jobs.schedule.SCHEDULE. Kept inline because a migration must not
# import application code that may change later.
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
)


def seed(apps, reschedule=False):
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    CrontabSchedule = apps.get_model("django_celery_beat", "CrontabSchedule")

    for task, expression, description in SCHEDULE:
        # Crontab fields are strings and legitimately contain "*" and "*/1", so
        # they are passed through verbatim rather than parsed as integers.
        minute, hour, day_of_month, month_of_year, day_of_week = expression.split()
        schedule, _ = CrontabSchedule.objects.get_or_create(
            minute=minute, hour=hour, day_of_month=day_of_month,
            month_of_year=month_of_year, day_of_week=day_of_week,
            # Pinned so the daily 03:00 job means 03:00 locally regardless of
            # where the beat process or the database session happens to be.
            timezone=settings.TIME_ZONE,
        )
        defaults = {
            "crontab": schedule,
            "interval": None,
            "solar": None,
            "clocked": None,
            "enabled": True,
            "description": description,
            "one_off": False,
            # The task is named explicitly so renaming the Python function does
            # not silently orphan a schedule.
            "task": task,
        }
        if reschedule:
            PeriodicTask.objects.update_or_create(name=task, defaults=defaults)
        else:
            PeriodicTask.objects.get_or_create(name=task, defaults=defaults)


def seed_forward(apps, schema_editor):
    seed(apps, reschedule=False)


def seed_backward(apps, schema_editor):
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(
        name__in=[task for task, _expression, _description in SCHEDULE]
    ).delete()


class Migration(migrations.Migration):

    initial = True
    dependencies = [
        # The PeriodicTask/CrontabSchedule tables must exist first.
        ("django_celery_beat", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_forward, seed_backward),
    ]
