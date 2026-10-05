"""Signals that keep the cached BusinessProfile honest.

The profile is read from the cache on every portal page, so a stale cache means
a business that renames itself keeps showing the old name until the cache entry
expires. Connecting the invalidation here rather than calling it from a form is
what makes it impossible to forget: any save or delete through the admin, a
script or the ORM invalidates it.

Note the old file is replaced after a delete too. Deletion is refused by the
model, but a `queryset.delete()` bypasses `Model.delete()`, so the receiver is
still needed.
"""

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .branding import invalidate_cache
from .models import BusinessProfile


@receiver(post_save, sender=BusinessProfile, dispatch_uid="core_invalidate_profile_save")
@receiver(post_delete, sender=BusinessProfile, dispatch_uid="core_invalidate_profile_delete")
def _invalidate(sender, **kwargs):
    invalidate_cache()
