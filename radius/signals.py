"""Automatic sync. Handlers only schedule work with transaction.on_commit (so the payment
callback transaction is never touched) and swallow errors (a RADIUS problem must never
break a payment or an admin save).

NOTE: QuerySet.update()/bulk_update()/bulk_create() do NOT emit signals. Use
radius.admin_utils.radius_sync_after on admin actions that use them; the periodic
`sync_radius_all` / `expire_radius_users` commands are the safety net.
"""
import logging
from functools import partial

from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from customers.models import Customer
from packages.models import Package
from vouchers.models import Voucher

from . import conf, services

logger = logging.getLogger(__name__)


def _safe(func, *args):
    try:
        func(*args)
    except Exception:
        logger.exception("radius: background sync failed (%s)", getattr(func, "__name__", func))


@receiver(post_save, sender=Voucher, dispatch_uid="radius.voucher_post_save")
def on_voucher_saved(sender, instance, created, raw=False, **kwargs):
    if raw or not conf.AUTOSYNC:
        return
    if created and instance.status == services.STATUS_UNUSED:
        return  # bulk stock: nothing to write, nothing to remove
    transaction.on_commit(partial(_safe, services.resync_voucher_pks, [instance.pk]))


@receiver(post_delete, sender=Voucher, dispatch_uid="radius.voucher_post_delete")
def on_voucher_deleted(sender, instance, **kwargs):
    if not conf.AUTOSYNC:
        return
    transaction.on_commit(partial(_safe, services.purge_usernames, [instance.code]))


@receiver(post_save, sender=Customer, dispatch_uid="radius.customer_post_save")
def on_customer_saved(sender, instance, created, raw=False, **kwargs):
    if raw or created or not conf.AUTOSYNC:
        return
    transaction.on_commit(partial(_safe, services.resync_customer, instance.pk))


@receiver(post_save, sender=Package, dispatch_uid="radius.package_post_save")
def on_package_saved(sender, instance, created, raw=False, **kwargs):
    if raw or created or not (conf.AUTOSYNC and conf.RESYNC_ON_PACKAGE_SAVE):
        return
    transaction.on_commit(partial(_safe, services.resync_package, instance.pk))
