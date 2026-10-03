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
from django.core.cache import cache
from django.http import Http404, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .models import Payment
from .services import (
    DuplicatePendingPaymentError,
    PaymentValidationError,
    initiate_payment,
    process_callback,
)

logger = logging.getLogger("payments.views")


def _client_ip(request):
    """Best-effort client IP, honouring one proxy hop."""
    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded_for:
        return forwarded_for.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "unknown")


def _rate_limited(key, limit, window_seconds):
    """Fixed-window counter in the cache. True when the caller is over the limit.

    Depends on a shared cache (Redis): with a per-process cache each gunicorn
    worker would keep its own counter.
    """
    try:
        count = cache.incr(key)
    except ValueError:
        # Key absent or expired; start a fresh window.
        cache.set(key, 1, timeout=window_seconds)
        count = 1
    return count > limit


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

    ip = _client_ip(request)
    if _rate_limited(
        f"ratelimit:initiate:ip:{ip}",
        settings.PAYMENT_RATE_LIMIT_PER_IP,
        settings.PAYMENT_RATE_LIMIT_IP_WINDOW_SECONDS,
    ):
        return JsonResponse({"error": "Too many requests, please try again shortly"}, status=429)

    if _rate_limited(
        f"ratelimit:initiate:phone:{phone}",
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
        ip = _client_ip(request)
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