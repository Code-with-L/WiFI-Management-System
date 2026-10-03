"""Re-sync the Celery schedule with jobs.schedule.SCHEDULE.

The data migration seeds the schedule on first deploy. Use this when a job's
schedule changes in a later release, or to restore entries an operator deleted.

    python manage.py sync_celery_schedule            # add missing, keep edits
    python manage.py sync_celery_schedule --reschedule  # overwrite edits too
    python manage.py sync_celery_schedule --show     # print and change nothing
"""

from django.conf import settings
from django.core.management.base import BaseCommand

from jobs.schedule import SCHEDULE, fields


class Command(BaseCommand):
    help = "Create or update the django-celery_beat PeriodicTask rows for the scheduled jobs."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reschedule", action="store_true",
            help="Overwrite crontab and description on entries that already exist.",
        )
        parser.add_argument(
            "--show", action="store_true",
            help="Print the current schedule and exit without writing.",
        )

    def handle(self, *args, **options):
        from django_celery_beat.models import PeriodicTask

        if options["show"]:
            for task, expression, description in SCHEDULE:
                row = PeriodicTask.objects.filter(name=task).first()
                state = f"enabled={row.enabled}" if row else "MISSING"
                print(f"{task:40} {expression:14} {state}")
            return

        created, updated, unchanged = self._sync(reschedule=options["reschedule"])
        self.stdout.write(self.style.SUCCESS(
            f"Schedule synced: created={created} updated={updated} unchanged={unchanged}"
        ))

    def _sync(self, *, reschedule):
        from django_celery_beat.models import CrontabSchedule, PeriodicTask

        created = updated = unchanged = 0
        for task, expression, description in SCHEDULE:
            minute, hour, day_of_month, month_of_year, day_of_week = fields(expression)
            schedule, _ = CrontabSchedule.objects.get_or_create(
                minute=minute, hour=hour, day_of_month=day_of_month,
                month_of_year=month_of_year, day_of_week=day_of_week,
                timezone=settings.TIME_ZONE,
            )
            row, was_created = PeriodicTask.objects.get_or_create(
                name=task,
                defaults={"task": task, "crontab": schedule, "enabled": True,
                          "description": description},
            )
            if was_created:
                created += 1
                continue
            if not reschedule:
                unchanged += 1
                continue
            row.task = task
            row.crontab = schedule
            row.interval = None
            row.solar = None
            row.clocked = None
            row.one_off = False
            row.description = description
            # Deliberately leaves `enabled` alone: an operator who disabled a
            # noisy job should not have it switched back on by a deploy.
            row.save()
            updated += 1
        return created, updated, unchanged
