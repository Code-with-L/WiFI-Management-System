"""Business logic for M-Pesa STK push payments.

Covers three things:
1. `initiate_payment`     - validate, create a pending Payment, fire the STK push.
2. `process_callback`     - handle Safaricom's callback idempotently.
3. `reconcile_pending_payments` - recover payments whose callback was lost.

The callback and the reconciliation job share one finalize path
(`_finalize_payment`), so a payment can never be settled twice no matter which
route arrives first.
"""

import logging
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from core.validators import normalize_kenyan_phone
from customers.models import Customer
from packages.models import Package
from vouchers.models import Voucher

from .daraja import DarajaClient, DarajaError, callback_url
from .models import Payment

logger = logging.getLogger("payments.services")

# A repeat STK push for the same phone+package inside this window is almost
# always a double-click, and M-Pesa would charge twice.
DUPLICATE_WINDOW_SECONDS = 120

# Reconciliation waits this long before asking Daraja (the callback may still be
# in flight) and gives up after RECONCILE_MAX_AGE_HOURS.
RECONCILE_MIN_AGE_SECONDS = 120
RECONCILE_MAX_AGE_HOURS = 24


class PaymentValidationError(Exception):
    """Raised for validation failures before a Payment row is created."""


class DuplicatePendingPaymentError(PaymentValidationError):
    """Raised when an identical pending payment already exists."""


def _issue_voucher(payment):
    """Create the paid voucher and attach it to the payment.

    Must be called inside the transaction that holds a lock on `payment`, so a
    retried callback cannot issue a second voucher.

    `code` is intentionally left to the model default: Voucher.code generates
    itself with the project alphabet, which excludes the ambiguous glyph pairs
    (0/O, 1/I/L, 2/Z, 5/S, 8/B). `batch_id` stays null because batch_id groups
    stock generated in bulk, not vouchers issued to a paying customer.
    """
    now = timezone.now()
    voucher = Voucher.objects.create(
        package=payment.package,
        customer=payment.customer,
        status=Voucher.Status.ACTIVE,
        activated_at=now,
        expires_at=now + timedelta(minutes=payment.package.duration_minutes),
    )
    payment.voucher = voucher
    payment.save(update_fields=["voucher", "updated_at"])
    return voucher


def initiate_payment(*, phone, package_id):
    """Create a pending Payment and trigger an STK push.

    Returns the Payment: `pending` if Daraja accepted the push, or `failed` with
    `failure_reason` set if it was rejected, so the caller never has to guess
    whether a row exists.

    Raises PaymentValidationError (no row created) for bad input, an inactive
    package, a blocked customer, or a duplicate in-flight payment.
    """
    try:
        normalized_phone = normalize_kenyan_phone(phone)
    except ValidationError as exc:
        raise PaymentValidationError("; ".join(exc.messages)) from exc

    try:
        package = Package.objects.get(pk=package_id, is_active=True)
    except (Package.DoesNotExist, ValueError, TypeError) as exc:
        raise PaymentValidationError("Package not found or no longer available") from exc

    customer, _ = Customer.objects.get_or_create(phone=normalized_phone)
    if customer.is_blocked:
        raise PaymentValidationError("This phone number is blocked from making purchases")

    cutoff = timezone.now() - timedelta(seconds=DUPLICATE_WINDOW_SECONDS)
    if Payment.objects.filter(
        phone=normalized_phone,
        package=package,
        status=Payment.Status.PENDING,
        created_at__gte=cutoff,
    ).exists():
        raise DuplicatePendingPaymentError(
            "A payment for this package is already in progress. "
            "Please wait a moment or check your phone."
        )

    payment = Payment.objects.create(
        customer=customer,
        package=package,
        amount=package.price,
        phone=normalized_phone,
        status=Payment.Status.PENDING,
    )

    try:
        client = DarajaClient()
        response = client.stk_push(
            phone=normalized_phone,
            amount=package.price,
            account_reference=settings.MPESA_ACCOUNT_REFERENCE,
            transaction_desc=settings.MPESA_TRANSACTION_DESC,
            callback_url=callback_url(settings.MPESA_CALLBACK_SECRET),
        )
    except DarajaError as exc:
        # Includes a missing/placeholder configuration, so a misconfigured
        # deployment fails the payment loudly instead of leaving it pending.
        payment.status = Payment.Status.FAILED
        payment.failure_reason = f"Daraja rejected STK push: {exc}"[:255]
        payment.save(update_fields=["status", "failure_reason", "updated_at"])
        logger.error("STK push failed for payment %s: %s", payment.pk, exc)
        return payment

    payment.checkout_request_id = response.get("CheckoutRequestID")
    payment.merchant_request_id = response.get("MerchantRequestID")
    payment.save(
        update_fields=["checkout_request_id", "merchant_request_id", "updated_at"]
    )
    return payment


def process_callback(payload):
    """Handle a Safaricom STK push callback.

    Returns the finalized Payment, or None if the payload was unusable or did
    not match any payment. Never raises: the caller must always acknowledge.
    """
    try:
        stk_callback = payload["Body"]["stkCallback"]
    except (KeyError, TypeError):
        logger.error("Malformed M-Pesa callback payload: missing Body.stkCallback")
        return None

    checkout_request_id = stk_callback.get("CheckoutRequestID")
    if not checkout_request_id:
        logger.error("M-Pesa callback missing CheckoutRequestID")
        return None

    metadata = {}
    for item in (stk_callback.get("CallbackMetadata") or {}).get("Item", []):
        name = item.get("Name")
        if name:
            metadata[name] = item.get("Value")

    return _finalize_payment(
        checkout_request_id=checkout_request_id,
        result_code=stk_callback.get("ResultCode"),
        result_desc=stk_callback.get("ResultDesc", ""),
        metadata=metadata or None,
        raw_payload=payload,
    )


def _finalize_payment(*, checkout_request_id, result_code, result_desc, metadata, raw_payload):
    """The single idempotent state transition, shared by callback and reconciler.

    The Payment row is locked for the duration, so a concurrent callback and
    reconciliation run cannot both issue a voucher.
    """
    try:
        result_code = int(result_code)
    except (TypeError, ValueError):
        logger.error(
            "Non-integer ResultCode=%r for CheckoutRequestID=%s",
            result_code,
            checkout_request_id,
        )
        return None

    with transaction.atomic():
        try:
            payment = (
                Payment.objects.select_for_update()
                .select_related("package", "customer")
                .get(checkout_request_id=checkout_request_id)
            )
        except Payment.DoesNotExist:
            logger.warning("No Payment found for CheckoutRequestID=%s", checkout_request_id)
            return None

        if payment.status == Payment.Status.SUCCESS:
            # Already settled. Safaricom retries callbacks, so this is expected.
            return payment

        payment.result_code = result_code
        payment.result_desc = result_desc[:255] if result_desc else ""
        if raw_payload is not None:
            payment.raw_callback = raw_payload

        if result_code == 0:
            return _settle_success(payment, metadata)

        if result_code == 1032:
            payment.status = Payment.Status.CANCELLED
            payment.failure_reason = result_desc or "Transaction cancelled by user"
            payment.save()
            logger.info("Payment %s cancelled by the customer", payment.pk)
            return payment

        payment.status = Payment.Status.FAILED
        payment.failure_reason = result_desc or f"M-Pesa ResultCode {result_code}"
        payment.save()
        logger.info("Payment %s failed: %s", payment.pk, payment.failure_reason)
        return payment


def _settle_success(payment, metadata):
    """Apply a ResultCode 0 result, issuing a voucher when it is safe to do so."""
    receipt = (metadata or {}).get("MpesaReceiptNumber")

    if not metadata or not receipt:
        # Confirmed by STK Query, which reports neither amount nor receipt. We
        # trust Safaricom's ResultCode but cannot verify what was paid, so the
        # payment is flagged for a human to reconcile against the statement.
        payment.status = Payment.Status.SUCCESS
        payment.needs_manual_review = True
        payment.failure_reason = (
            "Confirmed via STK query without callback metadata; verify amount "
            "and receipt against the M-Pesa statement"
        )
        payment.save()
        voucher = _issue_voucher(payment)
        logger.warning(
            "Payment %s settled via STK query without metadata; voucher id %s "
            "issued and flagged for review",
            payment.pk,
            voucher.pk,
        )
        return payment

    paid_amount = Decimal(str(metadata.get("Amount")))
    if paid_amount != payment.amount:
        payment.status = Payment.Status.FAILED
        payment.failure_reason = (
            f"Amount mismatch: expected KES {payment.amount}, "
            f"M-Pesa reported KES {paid_amount}"
        )
        payment.needs_manual_review = True
        payment.save()
        logger.error(
            "Amount mismatch on payment %s: expected %s, got %s",
            payment.pk,
            payment.amount,
            paid_amount,
        )
        return payment

    if (
        Payment.objects.filter(mpesa_receipt=receipt)
        .exclude(pk=payment.pk)
        .exists()
    ):
        payment.status = Payment.Status.FAILED
        payment.failure_reason = (
            f"M-Pesa receipt {receipt} is already recorded on another payment"
        )
        payment.needs_manual_review = True
        payment.save()
        logger.error("Duplicate M-Pesa receipt %s on payment %s", receipt, payment.pk)
        return payment

    payment.mpesa_receipt = receipt
    payment.status = Payment.Status.SUCCESS
    payment.save()
    voucher = _issue_voucher(payment)
    logger.info("Payment %s confirmed, voucher id %s issued", payment.pk, voucher.pk)
    return payment


def reconcile_pending_payments():
    """Recover payments whose callback never arrived.

    For every payment pending between RECONCILE_MIN_AGE_SECONDS and
    RECONCILE_MAX_AGE_HOURS old, ask Daraja for the final status and finalize
    through the same locked path the webhook uses. Anything still pending after
    RECONCILE_MAX_AGE_HOURS is treated as abandoned and failed.

    Idempotent, so it is safe to schedule every minute or two.

    Returns:
        The primary keys of the payments it finalized.
    """
    now = timezone.now()
    too_old_cutoff = now - timedelta(hours=RECONCILE_MAX_AGE_HOURS)
    young_enough_cutoff = now - timedelta(seconds=RECONCILE_MIN_AGE_SECONDS)

    stale = Payment.objects.filter(
        status=Payment.Status.PENDING, created_at__lt=too_old_cutoff
    )
    for payment in stale.iterator():
        payment.status = Payment.Status.FAILED
        payment.failure_reason = "No confirmation received from M-Pesa within 24 hours"
        payment.save(update_fields=["status", "failure_reason", "updated_at"])
        logger.warning("Abandoned pending payment %s with no confirmation", payment.pk)

    queryable = Payment.objects.filter(
        status=Payment.Status.PENDING,
        created_at__gte=too_old_cutoff,
        created_at__lte=young_enough_cutoff,
    ).exclude(checkout_request_id__isnull=True).exclude(checkout_request_id="")

    finalized = []
    try:
        client = DarajaClient()
    except DarajaError as exc:
        # Nothing to reconcile against; leave the payments pending and retry later.
        logger.error("Cannot reconcile pending payments: %s", exc)
        return finalized

    for payment in queryable.iterator():
        try:
            response = client.stk_query(payment.checkout_request_id)
        except DarajaError as exc:
            logger.info(
                "STK query inconclusive for payment %s, will retry later: %s", payment.pk, exc
            )
            continue

        updated = _finalize_payment(
            checkout_request_id=payment.checkout_request_id,
            result_code=response.get("ResultCode"),
            result_desc=response.get("ResultDesc", ""),
            metadata=None,
            raw_payload=response,
        )
        if updated is not None:
            finalized.append(updated.pk)

    return finalized