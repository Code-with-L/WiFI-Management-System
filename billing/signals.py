"""Receipts for M-Pesa payments, without touching the payment code.

The payment integration is an audit log: callbacks finalize payments and must not
grow billing concerns. So billing listens instead. The receiver is deliberately
inert unless a payment actually reached SUCCESS, and the work is deferred with
transaction.on_commit so a receipt is never created for a payment that then rolls
back.

Idempotency is enforced by the unique constraint on Invoice.source_payment, so a
retried callback, a second callback, or the backfill command all converge on one
invoice.
"""

import logging

from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from . import services
from .models import AuditLog

log = logging.getLogger(__name__)

# Stashed between pre_save and post_save by audit_product_change.
_PREVIOUS_ATTR = "_billing_previous_values"


@receiver(post_save, sender="payments.Payment", dispatch_uid="billing.payment_receipt")
def create_receipt_for_successful_payment(sender, instance, created, **kwargs):
    """Queue a paid receipt when a payment becomes successful.

    on_commit matters: the payment's own transaction finalises the voucher in the
    same commit, and a receipt raised before that commit could outlive a rollback.
    """
    if instance.status != instance.Status.SUCCESS:
        return
    payment_pk = instance.pk

    def _make_receipt():
        from payments.models import Payment

        try:
            payment = Payment.objects.select_related("customer", "package").get(
                pk=payment_pk)
        except Payment.DoesNotExist:
            return
        try:
            with transaction.atomic():
                invoice, created_invoice = services.invoice_for_payment(payment)
        except Exception:  # noqa: BLE001
            # A billing problem must never undo a paid payment, and must never
            # kill the worker mid-request. The backfill command picks these up.
            log.exception("billing: could not raise an invoice for payment %s", payment_pk)
            return
        if created_invoice:
            log.info("billing: raised %s for payment %s", invoice.number, payment_pk)

    transaction.on_commit(_make_receipt)


@receiver(pre_save, sender="billing.Product", dispatch_uid="billing.product_snapshot")
def remember_product_values(sender, instance, **kwargs):
    """Stash the current values before the row is overwritten.

    Reading them in post_save would be too late: the row already holds the new
    values, so nothing would ever look like a change.
    """
    if instance.pk is None:
        return
    tracked = tuple(services.PRODUCT_TRACKED_FIELDS)
    previous = sender.objects.filter(pk=instance.pk).values(*tracked).first()
    if previous is not None:
        setattr(instance, _PREVIOUS_ATTR, previous)


@receiver(post_save, sender="billing.Product", dispatch_uid="billing.product_price_audit")
def audit_product_change(sender, instance, created, **kwargs):
    """Record price, stock and activation changes to a product."""
    if created:
        services.record_audit(
            AuditLog.Action.PRODUCT_CREATE, obj=instance,
            message=f"{instance.name} created")
        return

    previous = getattr(instance, _PREVIOUS_ATTR, None)
    if not previous:
        return
    after = {field: getattr(instance, field) for field in services.PRODUCT_TRACKED_FIELDS}
    changes = services._product_changes(previous, after)
    if not changes:
        return
    services.record_audit(
        AuditLog.Action.PRODUCT_UPDATE, obj=instance,
        message=f"{instance.name}: {', '.join(sorted(changes))}",
        changes=changes)