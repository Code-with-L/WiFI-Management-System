"""Importing the Celery app here makes `shared_task` bind to it.

This must stay at the top of the package: celery's documentation warns that
loading the app at import time is what guarantees a worker started with
`celery -A hotspot` sees the same configuration as Django.
"""

from .celery import app as celery_app

__all__ = ("celery_app",)
