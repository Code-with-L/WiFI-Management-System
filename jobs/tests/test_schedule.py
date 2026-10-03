"""The schedule is seeded, consistent, and points at tasks that exist."""

from django.core.management import call_command
from django.test import TestCase

from jobs import schedule


class ScheduleDefinitionTests(TestCase):
    def test_task_names_match_registered_celery_tasks(self):
        import importlib

        from hotspot.celery import app

        # Importing the module is what registers the tasks with the app.
        importlib.import_module("jobs.tasks")

        for task_name, _expression, _description in schedule.SCHEDULE:
            self.assertIn(task_name, app.tasks, f"{task_name} is scheduled but not registered")

    def test_crontab_expressions_have_five_fields(self):
        for task, expression, _description in schedule.SCHEDULE:
            self.assertEqual(len(schedule.fields(expression)), 5, task)

    def test_task_names_are_unique(self):
        names = [task for task, _expression, _description in schedule.SCHEDULE]
        self.assertEqual(len(names), len(set(names)))

    def test_as_celery_schedule_builds_crontab_objects(self):
        built = schedule.as_celery_schedule()
        self.assertEqual(set(built), {task for task, _e, _d in schedule.SCHEDULE})
        # The daily job must mean 03:00 local, minute 0 hour 3.
        self.assertEqual(built["jobs.cleanup"].minute, {0})
        self.assertEqual(built["jobs.cleanup"].hour, {3})
        # A per-minute job must run on every minute of every hour.
        self.assertEqual(len(built["jobs.expire_vouchers"].minute), 60)

    def test_the_daily_cleanup_runs_at_three_in_the_morning(self):
        found = [expression for task, expression, _d in schedule.SCHEDULE
                 if task == "jobs.cleanup"]
        self.assertEqual(found, ["0 3 * * *"])


class SeededRowsTests(TestCase):
    """The data migration already ran for the test database."""

    def test_every_scheduled_job_has_a_row(self):
        from django_celery_beat.models import PeriodicTask

        for task, _expression, _description in schedule.SCHEDULE:
            row = PeriodicTask.objects.filter(name=task).first()
            self.assertIsNotNone(row, f"{task} has no PeriodicTask row")
            self.assertTrue(row.enabled)
            self.assertIsNotNone(row.crontab)

    def test_seeding_twice_does_not_duplicate(self):
        from django_celery_beat.models import PeriodicTask

        before = PeriodicTask.objects.count()
        call_command("sync_celery_schedule", verbosity=0)
        self.assertEqual(PeriodicTask.objects.count(), before)

    def test_show_does_not_write(self):
        from django_celery_beat.models import PeriodicTask

        before = PeriodicTask.objects.count()
        call_command("sync_celery_schedule", "--show", verbosity=0)
        self.assertEqual(PeriodicTask.objects.count(), before)

    def test_crontab_timezone_is_pinned_to_the_project_timezone(self):
        from django.conf import settings
        from django_celery_beat.models import PeriodicTask

        row = PeriodicTask.objects.get(name="jobs.cleanup")
        self.assertEqual(str(row.crontab.timezone), settings.TIME_ZONE)
