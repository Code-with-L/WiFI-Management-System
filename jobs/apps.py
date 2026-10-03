from django.apps import AppConfig


class JobsConfig(AppConfig):
    """Scheduled background jobs.

    No models of its own: run status lives in the cache and the schedule lives in
    django_celery_beat's tables. The app exists to give the tasks an import home
    and to carry the data migration that seeds the schedule.
    """

    name = "jobs"
    verbose_name = "Background jobs"
