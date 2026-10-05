"""Add the daily data-retention job to the seeded Celery schedule.

Follow-up to 0001, which seeded the original seven sweeps. Uses the same
`update_or_create` semantics as that migration's helper, so re-running it never
duplicates the row and it will happily move the time if the schedule changes.
"""

from django.conf import settings
from django.db import migrations

SCHEDULE = (
    ("jobs.retention", "30 3 * * *",
     "Apply data-retention windows: drop old session rows, redact old callbacks"),
)


def seed(apps, schema_editor=None):
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    CrontabSchedule = apps.get_model("django_celery_beat", "CrontabSchedule")

    for task, expression, description in SCHEDULE:
        minute, hour, day_of_month, month_of_year, day_of_week = expression.split()
        schedule, _ = CrontabSchedule.objects.get_or_create(
            minute=minute, hour=hour, day_of_month=day_of_month,
            month_of_year=month_of_year, day_of_week=day_of_week,
            # Pinned so 03:30 means 03:30 locally regardless of where the beat
            # process or the database session happens to be.
            timezone=settings.TIME_ZONE,
        )
        PeriodicTask.objects.update_or_create(
            name=task,
            defaults={
                "crontab": schedule,
                "interval": None,
                "solar": None,
                "clocked": None,
                "enabled": True,
                "description": description,
            },
        )


def seed_forward(apps, schema_editor):
    seed(apps)


def seed_backward(apps, schema_editor):
    PeriodicTask = apps.get_model("django_celery_beat", "PeriodicTask")
    PeriodicTask.objects.filter(
        name__in=[task for task, _expression, _description in SCHEDULE]
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("django_celery_beat", "0001_initial"),
        ("jobs", "0001_default_schedule"),
    ]

    operations = [
        migrations.RunPython(seed_forward, seed_backward),
    ]