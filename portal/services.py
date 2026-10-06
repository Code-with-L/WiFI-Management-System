"""Portal business logic.

Everything here reuses the existing models and services:
  - `core.validators.normalize_kenyan_phone` for phone normalization
  - `payments.services.initiate_payment` to start a payment
  - `vouchers.models.Voucher` for codes (generation is never duplicated)

No payment or code-generation logic is reimplemented in this app.
"""

from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from customers.models import Customer
from payments.models import Payment
from sessions_log.models import SessionLog
from vouchers.models import Voucher

# How long the waiting screen keeps polling before offering "try again".
POLL_TIMEOUT_SECONDS = 120

# Sign-in throttling. The caller's IP and the phone number are counted, so
# neither a single noisy device nor a spray across many devices gets through.
#
# The two limits are NOT the same number, and the reason is the shape of a
# hotspot. Every customer on one site reaches the portal through the same public
# address, so an IP-keyed counter counts the whole shop, while a phone-keyed one
# counts one person. A single number of 5 was therefore a shop-wide lockout: five
# wrong codes from one customer locked out everyone for 15 minutes, and anyone who
# knew the shop existed could cause that on purpose.
#
# So the per-phone number stays strict -- it is the one that identifies a
# customer -- and the per-IP number is scaled for ~100 customers sharing an
# address. All of them live in hotspot/settings.py so an operator can retune them
# from .env; `_limits_for` below is the single place that decides which pair a
# given scope gets. Nothing here duplicates a number, because a duplicate is how
# the two drifted apart in the first place.


class RedemptionError(Exception):
    """Voucher cannot be redeemed.

    `reason` is one of: invalid, revoked, used, expired.
    """

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------
def _fail_key(scope, identifier):
    return f"portal:fail:{scope}:{identifier}"


def _limits_for(scope):
    """(max_attempts, lockout_seconds) for a scope name.

    The scope string decides which pair applies, so a caller cannot accidentally
    give an IP scope the strict per-phone budget or the reverse. Anything ending
    in `-ip` is shared by the whole site and gets the generous pair; everything
    else identifies one customer, one receipt or one code and stays strict.
    """
    from django.conf import settings

    if scope == "ip":
        return (
            settings.LOGIN_MAX_ATTEMPTS_PER_IP,
            settings.LOGIN_LOCKOUT_SECONDS_PER_IP,
        )
    if scope == "redeem-ip":
        return (
            settings.REDEEM_MAX_ATTEMPTS_PER_IP,
            settings.REDEEM_LOCKOUT_SECONDS_PER_IP,
        )
    if scope == "redeem-code":
        return (
            settings.REDEEM_MAX_ATTEMPTS_PER_CODE,
            settings.REDEEM_LOCKOUT_SECONDS_PER_CODE,
        )
    if scope.startswith("recover-") and scope.endswith("-ip"):
        return (
            settings.RECOVER_MAX_ATTEMPTS_PER_IP,
            settings.RECOVER_LOCKOUT_SECONDS_PER_IP,
        )
    # Per-phone, per-receipt, per-code-by-default: strict, as before.
    return settings.LOGIN_MAX_ATTEMPTS, settings.LOGIN_LOCKOUT_SECONDS


def login_locked_out(scope, identifier):
    """True when this identifier has burnt through its attempts."""
    max_attempts, _ = _limits_for(scope)
    return cache.get(_fail_key(scope, identifier), 0) >= max_attempts


def record_login_failure(scope, identifier):
    """Count a failed attempt and return the running total.

    The counter expires after the *first* failure, so a persistent attacker is
    always eventually released rather than locked out forever by their own
    activity.
    """
    _, lockout_seconds = _limits_for(scope)
    key = _fail_key(scope, identifier)
    if cache.add(key, 1, timeout=lockout_seconds):
        return 1
    try:
        return cache.incr(key)
    except ValueError:
        # Key vanished between the add and the incr.
        cache.set(key, 1, timeout=lockout_seconds)
        return 1


def clear_login_failures(scope, identifier):
    cache.delete(_fail_key(scope, identifier))


# ---------------------------------------------------------------------------
# Codes
# ---------------------------------------------------------------------------
def normalize_voucher_code(value):
    """Clean up a code as typed by a customer.

    Matching only: codes are never generated here. `Voucher.save` applies the
    same rule, so this mirrors what is actually stored.
    """
    return (value or "").strip().upper()


@transaction.atomic
def redeem_voucher(*, code, customer):
    """Activate a code for `customer` and start its clock.

    The row is locked with `select_for_update` for the whole check-and-set, so
    two people tapping Redeem on the same printed code at the same moment cannot
    both win: the second transaction blocks, then re-reads the now-activated row
    and is rejected.

    Raises RedemptionError with a `reason` the view turns into a friendly
    message. Messages are deliberately vague about *why* a code is unusable so a
    stranger cannot probe which codes exist.
    """
    normalized = normalize_voucher_code(code)

    try:
        voucher = (
            Voucher.objects.select_for_update()
            .select_related("package")
            .get(code=normalized)
        )
    except Voucher.DoesNotExist:
        raise RedemptionError("invalid")

    if voucher.status == Voucher.Status.REVOKED:
        raise RedemptionError("revoked")
    if voucher.status == Voucher.Status.EXPIRED:
        raise RedemptionError("expired")
    if voucher.status != Voucher.Status.UNUSED:
        raise RedemptionError("used")
    if voucher.is_expired:
        raise RedemptionError("expired")

    now = timezone.now()
    voucher.status = Voucher.Status.ACTIVE
    voucher.customer = customer
    voucher.activated_at = now
    voucher.expires_at = now + timedelta(minutes=voucher.package.duration_minutes)
    voucher.save(
        update_fields=["status", "customer", "activated_at", "expires_at", "updated_at"]
    )
    return voucher


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------
def find_customer_for_code(*, phone, code):
    """Return the customer when `phone` and `code` belong together.

    Returns None for a bad pair *and* for a blocked customer, so the caller
    cannot tell the two apart from the outside.
    """
    customer = Customer.objects.filter(phone=phone).first()
    if customer is None or customer.is_blocked:
        return None

    voucher = (
        Voucher.objects.filter(code=normalize_voucher_code(code), customer=customer)
        .select_related("package")
        .first()
    )
    if voucher is None:
        return None

    return customer, voucher


def account_summary(customer, voucher=None):
    """Everything the account page shows for one customer.

    Usage figures come from `sessions_log`, summed over sessions started since
    the voucher's activation so an older code's traffic is not counted against
    the current one.
    """
    if voucher is None:
        voucher = (
            customer.vouchers.select_related("package")
            .order_by("-activated_at", "-created_at")
            .first()
        )

    summary = {
        "voucher": voucher,
        "remaining_seconds": None,
        "is_expired": False,
        "data_used_mb": 0,
        "data_limit_mb": None,
        "active_devices": 0,
        "max_devices": 0,
    }
    if voucher is None:
        return summary

    now = timezone.now()
    summary["data_limit_mb"] = voucher.package.data_limit_mb
    summary["max_devices"] = voucher.package.max_devices
    summary["is_expired"] = voucher.is_expired

    if voucher.expires_at is not None:
        summary["remaining_seconds"] = max(int((voucher.expires_at - now).total_seconds()), 0)

    sessions = SessionLog.objects.filter(customer=customer)
    if voucher.activated_at is not None:
        sessions = sessions.filter(started_at__gte=voucher.activated_at)

    summary["data_used_mb"] = (
        sessions.aggregate(total=Sum("data_used_mb"))["total"] or 0
    )
    summary["active_devices"] = sessions.filter(ended_at__isnull=True).count()
    return summary


def payment_history(customer, page_size=10):
    """This customer's own payments, newest first. Never another customer's."""
    return Payment.objects.filter(customer=customer).select_related("package")


# ---------------------------------------------------------------------------
# Presentation helpers
#
# Built in Python rather than with template filters so the units can be
# translated and so the templates stay free of logic.
# ---------------------------------------------------------------------------
def remaining_label(seconds, language):
    """Human phrasing for a remaining-time span, e.g. '2 hours 5 minutes'."""
    from .translations import translate

    if seconds is None:
        return ""
    seconds = int(max(seconds, 0))

    days, remainder = divmod(seconds, 60 * 60 * 24)
    hours, remainder = divmod(remainder, 60 * 60)
    minutes = remainder // 60

    parts = []
    if days:
        key = "unit_days" if days != 1 else "unit_day"
        parts.append(f"{days} {translate(key, language)}")
    if hours:
        key = "unit_hours" if hours != 1 else "unit_hour"
        parts.append(f"{hours} {translate(key, language)}")
    if minutes and not days:
        key = "unit_minutes" if minutes != 1 else "unit_minute"
        parts.append(f"{minutes} {translate(key, language)}")
    if not parts:
        parts.append(f"0 {translate('unit_minutes', language)}")
    return " ".join(parts)


def devices_label(used, allowed, language):
    """e.g. '1 of 3 devices'."""
    from .translations import translate

    return translate("devices_allowed", language).format(used=used, allowed=allowed)


# ---------------------------------------------------------------------------
# Lost voucher recovery
# ---------------------------------------------------------------------------
def find_recoverable_payment(phone):
    """The most recent paid-and-fulfilled payment for `phone`, if any."""
    return (
        Payment.objects.filter(
            phone=phone,
            status=Payment.Status.SUCCESS,
            voucher__isnull=False,
        )
        .select_related("voucher", "package")
        .order_by("-created_at")
        .first()
    )


def mask_voucher_code(code):
    """Show only the tail of a code, e.g. ``****AB3K``."""
    code = code or ""
    return "*" * 4 + code[-4:] if len(code) > 4 else "*" * len(code)


def find_payment_by_receipt(*, phone, receipt):
    """Match a phone number plus M-Pesa receipt to a paid, fulfilled payment.

    Both must match. The receipt is the second factor: knowing someone's phone
    number is not enough to read their voucher.
    """
    receipt = (receipt or "").strip().upper()
    if not receipt:
        return None

    return (
        Payment.objects.filter(
            phone=phone,
            status=Payment.Status.SUCCESS,
            voucher__isnull=False,
            mpesa_receipt=receipt,
        )
        .select_related("voucher", "package")
        .order_by("-created_at")
        .first()
    )