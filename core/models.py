from django.db import models


class TimeStampedModel(models.Model):
    """Abstract base adding `created_at` / `updated_at` to every model.

    Neither field is indexed here: each concrete model declares indexes that
    match the way it is actually queried (usually alongside another column),
    which keeps the index count down.
    """

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True