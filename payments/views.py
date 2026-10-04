"""Public API for initiating M-Pesa payments, reading payment status, and
receiving Safaricom's STK push callback.

Daraja callbacks are not signed. The defences here are:
1. A long random secret embedded in the callback URL path, compared with
   hmac.compare_digest.
2. An optional source-IP allowlist.
3. Verifying the paid amount against the expected amount.
4. STK Query reconciliation for anything that looks wrong.

The status endpoint additionally requires a per-payment secret, because payment
IDs are sequential and voucher codes are bearer tokens: without it, anyone could
walk the IDs and harvest paid vouchers.
"""

import hmac
import json
import logging

from django.conf import settings
from django.http import Http404, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from core.net import client_ip, rate_limited

from .models import Payment
from .services import (
    DuplicatePendingPaymentError,
    PaymentValidationError,
    initiate_payment,
    process_callback,
)

logger = logging.getLogger("payments.views")


def _phone_scope(raw_phone):
    """Canonical form of a phone number for use in a rate-limit key."""
    from django.core.exceptions import ValidationError

    from core.validators import normalize_kenyan_phone

    try:
        return normalize_kenyan_phone(raw_phone)
    except ValidationError:
        return raw_phone or "unknown"


@csrf_exempt
@require_http_methods(["POST"])
def initiate_payment_view(request):
    """Start an STK push. Returns the payment id plus the token needed to poll it."""
    try:
        body = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON body"}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({"error": "Invalid JSON body"}, status=400)

    phone = str(body.get("phone", "")).strip()
    package_id = body.get("package_id")
    if not phone or not package_id:
        return JsonResponse({"error": "phone and package_id are required"}, status=400)

    # Normalise before keying. The raw body value let one MSISDN be spelled
    # four ways ("0712...", "+254 712...", "254712...", "0712-...") to occupy
    # four separate rate-limit buckets, so the per-phone limit could be walked
    # straight around. An unparseable number falls back to the raw string so
    # junk still counts towards the limit instead of getting a free pass.
    phone_scope = _phone_scope(phone)

    ip = client_ip(request)
    if rate_limited(
        f"ratelimit:initiate:ip:{ip}",
        settings.PAYMENT_RATE_LIMIT_PER_IP,
        settings.PAYMENT_RATE_LIMIT_IP_WINDOW_SECONDS,
    ):
        return JsonResponse({"error": "Too many requests, please try again shortly"}, status=429)

    if rate_limited(
        f"ratelimit:initiate:phone:{phone_scope}",
        settings.PAYMENT_RATE_LIMIT_PER_PHONE,
        settings.PAYMENT_RATE_LIMIT_PHONE_WINDOW_SECONDS,
    ):
        return JsonResponse(
            {"error": "Too many requests for this phone number, please wait"}, status=429
        )

    try:
        payment = initiate_payment(phone=phone, package_id=package_id)
    except DuplicatePendingPaymentError as exc:
        return JsonResponse({"error": str(exc)}, status=409)
    except PaymentValidationError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    return JsonResponse(
        {
            "payment_id": payment.id,
            # Shown once; the caller must present it to read the status later.
            "status_token": payment.public_token,
            "status": payment.status,
            "failure_reason": payment.failure_reason or None,
        },
        status=201 if payment.status == Payment.Status.PENDING else 200,
    )


@require_http_methods(["GET"])
def payment_status_view(request, payment_id):
    """Read a payment's outcome. Requires the token issued at payment time.

    Deliberately 404s on a token mismatch so the endpoint does not confirm
    which payment IDs exist.
    """
    token = request.GET.get("token", "")
    try:
        payment = Payment.objects.select_related("voucher", "package").get(pk=payment_id)
    except Payment.DoesNotExist:
        raise Http404

    if not token or not hmac.compare_digest(token, payment.public_token):
        logger.warning("Rejected status request for payment %s: bad token", payment_id)
        raise Http404

    data = {"payment_id": payment.id, "status": payment.status}
    voucher = payment.voucher
    if payment.status == Payment.Status.SUCCESS and voucher is not None:
        data["voucher_code"] = voucher.code
        data["expires_at"] = voucher.expires_at.isoformat()
    elif payment.status == Payment.Status.PENDING:
        data["message"] = "Check your phone and enter your M-Pesa PIN."
    if payment.status in (Payment.Status.FAILED, Payment.Status.CANCELLED):
        if payment.failure_reason:
            data["failure_reason"] = payment.failure_reason
    return JsonResponse(data)


@csrf_exempt
@require_http_methods(["POST"])
def mpesa_callback_view(request, secret):
    """Receive Safaricom's STK push result. Always answers 200 on a valid path."""
    expected_secret = settings.MPESA_CALLBACK_SECRET
    if not expected_secret or not hmac.compare_digest(str(secret), str(expected_secret)):
        # 404 rather than 403 so scanning noise cannot tell this endpoint exists.
        logger.warning("Rejected M-Pesa callback with an invalid path secret")
        raise Http404

    allowed_ips = settings.MPESA_ALLOWED_CALLBACK_IPS
    if allowed_ips:
        ip = client_ip(request)
        if ip not in allowed_ips:
            logger.warning("Rejected M-Pesa callback from disallowed IP %s", ip)
            raise Http404

    accepted = JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        logger.error("M-Pesa callback: invalid JSON body")
        return accepted

    try:
        process_callback(payload)
    except Exception:
        # Never leak internals to Safaricom, and always acknowledge so a genuine
        # bug here cannot trigger a retry storm. Reconciliation is the backstop.
        logger.exception("Unhandled error while processing the M-Pesa callback")

    return accepted