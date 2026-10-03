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

app = Celery("hotspot")

# All Celery configuration lives in Django settings under the CELERY_ prefix.
app.config_from_object("django.conf:settings", namespace="CELERY")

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
