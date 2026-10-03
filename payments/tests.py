"""Tests for the payment ledger and the M-Pesa STK push integration.

Daraja is never contacted for real: `payments.daraja.requests.request` is
patched so the whole flow, including callbacks and reconciliation, runs offline.
"""

import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from customers.models import Customer
from packages.models import Package
from vouchers.models import Voucher

from .models import Payment
from .services import (
    DuplicatePendingPaymentError,
    PaymentValidationError,
    initiate_payment,
    process_callback,
    reconcile_pending_payments,
)

MPESA_TEST_SETTINGS = {
    "MPESA_ENV": "sandbox",
    "MPESA_CONSUMER_KEY": "test-key",
    "MPESA_CONSUMER_SECRET": "test-secret",
    "MPESA_SHORTCODE": "174379",
    "MPESA_PASSKEY": "test-passkey",
    "MPESA_TRANSACTION_TYPE": "CustomerPayBillOnline",
    "MPESA_ACCOUNT_REFERENCE": "HOTSPOT",
    "MPESA_TRANSACTION_DESC": "WiFi Access",
    "MPESA_CALLBACK_BASE_URL": "https://example.ngrok.io",
    "MPESA_CALLBACK_SECRET": "super-secret-token",
    "MPESA_ALLOWED_CALLBACK_IPS": [],
    "MPESA_MAX_RETRIES": 1,
    "PAYMENT_RATE_LIMIT_PER_IP": 100,
    "PAYMENT_RATE_LIMIT_PER_PHONE": 100,
}


class MockResponse:
    """Minimal stand-in for requests.Response."""

    def __init__(self, json_data, status_code=200):
        self._json_data = json_data
        self.status_code = status_code

    def json(self):
        return self._json_data


def make_requests_mock(
    checkout_request_id="ws_CO_test123",
    stk_push_response_code="0",
    stk_query_response=None,
):
    """Build a side_effect that answers all three Daraja endpoints."""

    def _side_effect(method, url, headers=None, json=None, auth=None, timeout=None):
        if "oauth/v1/generate" in url:
            return MockResponse({"access_token": "fake-token", "expires_in": 3599})
        if "stkpush/v1/processrequest" in url:
            if str(stk_push_response_code) != "0":
                # Rejection: Daraja sends an errorMessage, not a success blurb.
                return MockResponse(
                    {
                        "MerchantRequestID": "merchant-1",
                        "CheckoutRequestID": checkout_request_id,
                        "ResponseCode": stk_push_response_code,
                        "ResponseDescription": "Invalid token",
                        "errorMessage": "Invalid token",
                    }
                )
            return MockResponse(
                {
                    "MerchantRequestID": "merchant-1",
                    "CheckoutRequestID": checkout_request_id,
                    "ResponseCode": stk_push_response_code,
                    "ResponseDescription": "Success. Request accepted for processing",
                }
            )
        if "stkpushquery/v1/query" in url:
            return MockResponse(
                stk_query_response
                or {
                    "ResultCode": "0",
                    "ResultDesc": "The service request is processed successfully.",
                }
            )
        raise AssertionError(f"Unexpected URL called in test: {url}")

    return _side_effect


# ---------------------------------------------------------------------------
# Ledger behaviour (no Daraja involved)
# ---------------------------------------------------------------------------
class PaymentModelTests(TestCase):
    def setUp(self):
        self.package = Package.objects.create(
            name="Hour",
            price=Decimal("20.00"),
            duration_minutes=60,
            speed_down_kbps=2000,
            speed_up_kbps=1000,
        )
        self.customer = Customer.objects.create(phone="0712345678")

    def pay(self, **overrides):
        defaults = {
            "customer": self.customer,
            "package": self.package,
            "amount": Decimal("20.00"),
            "phone": self.customer.phone,
            "status": Payment.Status.PENDING,
        }
        defaults.update(overrides)
        return Payment.objects.create(**defaults)

    def test_defaults(self):
        payment = self.pay()
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.assertIsNone(payment.checkout_request_id)
        self.assertIsNone(payment.mpesa_receipt)
        self.assertIsNone(payment.raw_callback)
        self.assertEqual(payment.failure_reason, "")
        self.assertFalse(payment.needs_manual_review)
        self.assertIsNone(payment.voucher)
        self.assertFalse(payment.is_successful)

    def test_public_token_is_generated_and_unique(self):
        first = self.pay()
        second = self.pay()
        self.assertTrue(first.public_token)
        self.assertNotEqual(first.public_token, second.public_token)
        self.assertGreaterEqual(len(first.public_token), 32)

    def test_unique_nullable_fields_allow_several_pending_payments(self):
        # NULLs do not collide in PostgreSQL, which is what an "unknown yet"
        # checkout ID means.
        self.pay()
        self.pay()
        self.assertEqual(Payment.objects.count(), 2)

    def test_duplicate_checkout_request_id_is_rejected(self):
        self.pay(checkout_request_id="req-1")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.pay(checkout_request_id="req-1")

    def test_duplicate_mpesa_receipt_is_rejected(self):
        self.pay(mpesa_receipt="QJG1234")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.pay(mpesa_receipt="QJG1234")

    def test_raw_callback_is_stored_as_json(self):
        payload = {"Body": {"stkCallback": {"ResultCode": 0}}}
        payment = self.pay(status=Payment.Status.SUCCESS, raw_callback=payload)
        payment.refresh_from_db()
        self.assertEqual(payment.raw_callback["Body"]["stkCallback"]["ResultCode"], 0)

    def test_amount_cannot_be_negative(self):
        with self.assertRaises(ValidationError):
            self.pay(amount=Decimal("-1.00")).full_clean()

    def test_str_is_readable(self):
        payment = self.pay(status=Payment.Status.SUCCESS)
        self.assertIn("254712345678", str(payment))
        self.assertIn("Success", str(payment))


class PaymentAdminTests(TestCase):
    """Payments are an audit log and must be view-only in the admin."""

    def setUp(self):
        self.admin_user = User.objects.create_superuser(
            username="boss", password="pw", email="boss@example.com"
        )
        self.client.login(username="boss", password="pw")

        self.package = Package.objects.create(
            name="Hour",
            price=Decimal("20.00"),
            duration_minutes=60,
            speed_down_kbps=2000,
            speed_up_kbps=1000,
        )
        self.customer = Customer.objects.create(phone="0712345678")
        self.payment = Payment.objects.create(
            customer=self.customer,
            package=self.package,
            amount=Decimal("20.00"),
            phone=self.customer.phone,
        )

    def test_changelist_is_reachable(self):
        url = reverse("admin:payments_payment_changelist")
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_add_is_not_allowed(self):
        url = reverse("admin:payments_payment_add")
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_change_form_is_read_only(self):
        url = reverse("admin:payments_payment_change", args=[self.payment.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["adminform"].fields), 0)

    def test_delete_is_not_allowed(self):
        url = reverse("admin:payments_payment_delete", args=[self.payment.pk])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_needs_review_payments_can_be_filtered(self):
        url = reverse("admin:payments_payment_changelist")
        flagged = Payment.objects.create(
            customer=self.customer,
            package=self.package,
            amount=Decimal("20.00"),
            phone=self.customer.phone,
            needs_manual_review=True,
        )
        response = self.client.get(url, {"needs_manual_review__exact": "1"})
        self.assertContains(response, str(flagged.amount))


# ---------------------------------------------------------------------------
# M-Pesa / Daraja integration
# ---------------------------------------------------------------------------
@override_settings(**MPESA_TEST_SETTINGS)
class MpesaFlowTests(TestCase):
    def setUp(self):
        cache.clear()
        self.package = Package.objects.create(
            name="1 Hour",
            price=Decimal("10.00"),
            duration_minutes=60,
            data_limit_mb=None,
            speed_down_kbps=2048,
            speed_up_kbps=1024,
            max_devices=1,
            is_active=True,
        )
        self.phone = "254712345678"

    def success_payload(self, checkout_request_id, amount="10", receipt="NLJ7RT61SV"):
        return {
            "Body": {
                "stkCallback": {
                    "MerchantRequestID": "merchant-1",
                    "CheckoutRequestID": checkout_request_id,
                    "ResultCode": 0,
                    "ResultDesc": "The service request is processed successfully.",
                    "CallbackMetadata": {
                        "Item": [
                            {"Name": "Amount", "Value": float(amount)},
                            {"Name": "MpesaReceiptNumber", "Value": receipt},
                            {"Name": "TransactionDate", "Value": 20240101120000},
                            {"Name": "PhoneNumber", "Value": 254712345678},
                        ]
                    },
                }
            }
        }

    def cancelled_payload(self, checkout_request_id):
        return {
            "Body": {
                "stkCallback": {
                    "MerchantRequestID": "merchant-1",
                    "CheckoutRequestID": checkout_request_id,
                    "ResultCode": 1032,
                    "ResultDesc": "Request cancelled by user",
                }
            }
        }

    # -- happy path ----------------------------------------------------

    @patch("payments.daraja.requests.request")
    def test_successful_payment_flow_creates_voucher(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_success")

        payment = initiate_payment(phone=self.phone, package_id=self.package.id)
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.assertEqual(payment.checkout_request_id, "ws_CO_success")
        self.assertEqual(payment.merchant_request_id, "merchant-1")
        self.assertEqual(payment.amount, Decimal("10.00"))

        process_callback(self.success_payload("ws_CO_success"))

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.SUCCESS)
        self.assertEqual(payment.mpesa_receipt, "NLJ7RT61SV")
        self.assertEqual(payment.result_code, 0)
        self.assertFalse(payment.needs_manual_review)

        voucher = payment.voucher
        self.assertIsNotNone(voucher)
        self.assertEqual(voucher.status, Voucher.Status.ACTIVE)
        self.assertEqual(voucher.customer, payment.customer)
        self.assertEqual(voucher.package, self.package)
        # Voucher codes use the project alphabet, which excludes ambiguous glyphs.
        self.assertEqual(len(voucher.code), 8)
        self.assertFalse(set(voucher.code) & set("01OILZB"))
        # Issued vouchers are not part of a bulk batch.
        self.assertIsNone(voucher.batch_id)
        self.assertEqual(Voucher.objects.count(), 1)

    @patch("payments.daraja.requests.request")
    def test_voucher_expiry_follows_package_duration(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_exp")
        payment = initiate_payment(phone=self.phone, package_id=self.package.id)
        process_callback(self.success_payload("ws_CO_exp"))

        payment.refresh_from_db()
        delta = payment.voucher.expires_at - payment.voucher.activated_at
        self.assertEqual(int(delta.total_seconds()), 60 * 60)

    # -- failure paths -------------------------------------------------

    @patch("payments.daraja.requests.request")
    def test_duplicate_callback_is_idempotent(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_dup")
        payment = initiate_payment(phone=self.phone, package_id=self.package.id)

        payload = self.success_payload("ws_CO_dup", receipt="DUPREC001")
        process_callback(payload)
        process_callback(payload)  # Safaricom does retry callbacks
        process_callback(payload)

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.SUCCESS)
        self.assertEqual(Voucher.objects.count(), 1)

    @patch("payments.daraja.requests.request")
    def test_cancelled_payment_issues_no_voucher(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_cancel")
        payment = initiate_payment(phone=self.phone, package_id=self.package.id)

        process_callback(self.cancelled_payload("ws_CO_cancel"))

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.CANCELLED)
        self.assertEqual(payment.result_code, 1032)
        self.assertEqual(Voucher.objects.count(), 0)

    @patch("payments.daraja.requests.request")
    def test_amount_mismatch_is_not_fulfilled(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_mismatch")
        payment = initiate_payment(phone=self.phone, package_id=self.package.id)

        process_callback(self.success_payload("ws_CO_mismatch", amount="1"))

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertTrue(payment.needs_manual_review)
        self.assertIn("Amount mismatch", payment.failure_reason)
        self.assertEqual(Voucher.objects.count(), 0)

    @patch("payments.daraja.requests.request")
    def test_duplicate_receipt_is_rejected(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_r1")
        first = initiate_payment(phone=self.phone, package_id=self.package.id)
        process_callback(self.success_payload("ws_CO_r1", receipt="SHARED01"))
        first.refresh_from_db()
        self.assertEqual(first.status, Payment.Status.SUCCESS)

        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_r2")
        second = initiate_payment(phone=self.phone, package_id=self.package.id)
        process_callback(self.success_payload("ws_CO_r2", receipt="SHARED01"))
        second.refresh_from_db()

        self.assertEqual(second.status, Payment.Status.FAILED)
        self.assertTrue(second.needs_manual_review)
        self.assertIn("already recorded", second.failure_reason)
        self.assertEqual(Voucher.objects.count(), 1)  # only the first payment's

    @patch("payments.daraja.requests.request")
    def test_daraja_rejection_fails_the_payment_immediately(self, mock_request):
        mock_request.side_effect = make_requests_mock(
            checkout_request_id="ws_CO_rej", stk_push_response_code="1"
        )
        payment = initiate_payment(phone=self.phone, package_id=self.package.id)
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertIsNotNone(payment.failure_reason)
        self.assertIsNone(payment.voucher)

    def test_unconfigured_mpesa_fails_loudly(self):
        """Empty credentials must fail the payment, not raise a 500."""
        with override_settings(
            MPESA_CONSUMER_KEY="",
            MPESA_CONSUMER_SECRET="",
            MPESA_SHORTCODE="",
            MPESA_PASSKEY="",
        ):
            payment = initiate_payment(phone=self.phone, package_id=self.package.id)
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertIn("not configured", payment.failure_reason)

    def test_placeholder_callback_secret_is_rejected(self):
        with override_settings(MPESA_CALLBACK_SECRET="change-me-to-a-long-random-token"):
            payment = initiate_payment(phone=self.phone, package_id=self.package.id)
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertIn("placeholder", payment.failure_reason)

    # -- validation ----------------------------------------------------

    def test_invalid_phone_is_rejected_before_daraja(self):
        with self.assertRaises(PaymentValidationError):
            initiate_payment(phone="12345", package_id=self.package.id)
        self.assertEqual(Payment.objects.count(), 0)

    def test_local_phone_format_is_normalized(self):
        with patch("payments.daraja.requests.request") as mock_request:
            mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_norm")
            payment = initiate_payment(phone="0712345678", package_id=self.package.id)
        self.assertEqual(payment.phone, "254712345678")

    def test_inactive_package_is_rejected(self):
        self.package.is_active = False
        self.package.save()
        with self.assertRaises(PaymentValidationError):
            initiate_payment(phone=self.phone, package_id=self.package.id)

    def test_blocked_customer_cannot_initiate(self):
        Customer.objects.create(phone=self.phone, is_blocked=True)
        with self.assertRaises(PaymentValidationError):
            initiate_payment(phone=self.phone, package_id=self.package.id)
        self.assertEqual(Payment.objects.count(), 0)

    @patch("payments.daraja.requests.request")
    def test_duplicate_pending_payment_is_blocked(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_first")
        initiate_payment(phone=self.phone, package_id=self.package.id)
        with self.assertRaises(DuplicatePendingPaymentError):
            initiate_payment(phone=self.phone, package_id=self.package.id)
        self.assertEqual(Payment.objects.count(), 1)

    @patch("payments.daraja.requests.request")
    def test_duplicate_window_expires(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_win")
        payment = initiate_payment(phone=self.phone, package_id=self.package.id)
        Payment.objects.filter(pk=payment.pk).update(
            created_at=timezone.now() - timedelta(minutes=5)
        )
        # Outside the 2-minute window, so a second attempt is allowed. Each push
        # needs its own checkout ID: the column is unique.
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_win2")
        initiate_payment(phone=self.phone, package_id=self.package.id)
        self.assertEqual(Payment.objects.count(), 2)

    # -- reconciliation ------------------------------------------------

    @patch("payments.daraja.requests.request")
    def test_reconcile_picks_up_a_lost_callback(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_lost")
        payment = initiate_payment(phone=self.phone, package_id=self.package.id)
        Payment.objects.filter(pk=payment.pk).update(
            created_at=timezone.now() - timedelta(minutes=5)
        )

        finalized = reconcile_pending_payments()

        payment.refresh_from_db()
        self.assertIn(payment.pk, finalized)
        self.assertEqual(payment.status, Payment.Status.SUCCESS)
        # STK Query reports neither amount nor receipt, so it cannot be verified.
        self.assertTrue(payment.needs_manual_review)
        self.assertIsNotNone(payment.voucher)

    @patch("payments.daraja.requests.request")
    def test_reconcile_abandons_very_old_pending_payments(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_old")
        payment = initiate_payment(phone=self.phone, package_id=self.package.id)
        Payment.objects.filter(pk=payment.pk).update(
            created_at=timezone.now() - timedelta(hours=25)
        )

        finalized = reconcile_pending_payments()

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertIn("24 hours", payment.failure_reason)
        self.assertEqual(finalized, [])
        self.assertEqual(Voucher.objects.count(), 0)

    @patch("payments.daraja.requests.request")
    def test_reconcile_leaves_recent_payments_alone(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_new")
        payment = initiate_payment(phone=self.phone, package_id=self.package.id)

        self.assertEqual(reconcile_pending_payments(), [])
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.PENDING)

    @patch("payments.daraja.requests.request")
    def test_reconcile_is_idempotent(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_idem")
        payment = initiate_payment(phone=self.phone, package_id=self.package.id)
        Payment.objects.filter(pk=payment.pk).update(
            created_at=timezone.now() - timedelta(minutes=5)
        )

        first = reconcile_pending_payments()
        second = reconcile_pending_payments()

        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(Voucher.objects.count(), 1)

    # -- callback payloads ---------------------------------------------

    def test_malformed_callback_is_ignored(self):
        self.assertIsNone(process_callback({}))
        self.assertIsNone(process_callback({"Body": {}}))
        self.assertIsNone(process_callback({"Body": {"stkCallback": {"ResultCode": 0}}}))

    def test_callback_for_unknown_checkout_id_is_ignored(self):
        payload = self.success_payload("ws_CO_does_not_exist")
        self.assertIsNone(process_callback(payload))


@override_settings(**MPESA_TEST_SETTINGS)
class MpesaApiTests(TestCase):
    """The HTTP surface: initiate, status and callback endpoints."""

    def setUp(self):
        cache.clear()
        self.package = Package.objects.create(
            name="1 Hour",
            price=Decimal("10.00"),
            duration_minutes=60,
            speed_down_kbps=2048,
            speed_up_kbps=1024,
            is_active=True,
        )
        self.customer = Customer.objects.create(phone="254712345678")
        self.secret = MPESA_TEST_SETTINGS["MPESA_CALLBACK_SECRET"]

    def payment(self, **overrides):
        defaults = {
            "customer": self.customer,
            "package": self.package,
            "amount": Decimal("10.00"),
            "phone": self.customer.phone,
        }
        defaults.update(overrides)
        return Payment.objects.create(**defaults)

    def success_payload(self, checkout_request_id, receipt="RCPT12345"):
        return {
            "Body": {
                "stkCallback": {
                    "MerchantRequestID": "merchant-1",
                    "CheckoutRequestID": checkout_request_id,
                    "ResultCode": 0,
                    "ResultDesc": "The service request is processed successfully.",
                    "CallbackMetadata": {
                        "Item": [
                            {"Name": "Amount", "Value": 10.0},
                            {"Name": "MpesaReceiptNumber", "Value": receipt},
                        ]
                    },
                }
            }
        }

    # -- initiate ------------------------------------------------------

    def post_initiate(self, body):
        return self.client.post(
            reverse("payments:initiate"),
            data=json.dumps(body),
            content_type="application/json",
        )

    @patch("payments.daraja.requests.request")
    def test_initiate_returns_a_status_token(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_api")
        response = self.post_initiate({"phone": "254712345678", "package_id": self.package.id})

        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["status"], "pending")
        self.assertTrue(body["status_token"])

    def test_initiate_requires_phone_and_package(self):
        response = self.post_initiate({"phone": "254712345678"})
        self.assertEqual(response.status_code, 400)

    def test_initiate_rejects_invalid_json(self):
        response = self.client.post(
            reverse("payments:initiate"),
            data="not json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_initiate_rejects_a_bad_phone(self):
        response = self.post_initiate({"phone": "12345", "package_id": self.package.id})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Kenyan", response.json()["error"])

    def test_initiate_is_rate_limited_per_phone(self):
        with override_settings(PAYMENT_RATE_LIMIT_PER_PHONE=1):
            for _ in range(3):
                response = self.post_initiate(
                    {"phone": "254712345678", "package_id": self.package.id}
                )
        self.assertEqual(response.status_code, 429)

    # -- status --------------------------------------------------------

    def test_status_requires_the_token(self):
        payment = self.payment()
        url = reverse("payments:status", args=[payment.pk])

        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(url, {"token": "wrong"}).status_code, 404)
        self.assertEqual(
            self.client.get(url, {"token": payment.public_token}).status_code, 200
        )

    def test_status_does_not_leak_a_voucher_without_the_token(self):
        voucher = Voucher.objects.create(
            package=self.package,
            customer=self.customer,
            status=Voucher.Status.ACTIVE,
        )
        payment = self.payment(status=Payment.Status.SUCCESS, voucher=voucher)
        url = reverse("payments:status", args=[payment.pk])

        leaked = self.client.get(url).content.decode()
        self.assertNotIn(voucher.code, leaked)

    def test_status_returns_the_voucher_once_paid(self):
        voucher = Voucher.objects.create(
            package=self.package,
            customer=self.customer,
            status=Voucher.Status.ACTIVE,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        payment = self.payment(status=Payment.Status.SUCCESS, voucher=voucher)
        response = self.client.get(
            reverse("payments:status", args=[payment.pk]),
            {"token": payment.public_token},
        )
        body = response.json()
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["voucher_code"], voucher.code)
        self.assertIn("expires_at", body)

    def test_status_for_unknown_payment_is_404(self):
        response = self.client.get(
            reverse("payments:status", args=[999999]), {"token": "whatever"}
        )
        self.assertEqual(response.status_code, 404)

    # -- callback ------------------------------------------------------

    def post_callback(self, secret, payload):
        return self.client.post(
            reverse("payments:mpesa-callback", args=[secret]),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_callback_with_wrong_secret_is_404(self):
        response = self.post_callback("wrong-secret", {})
        self.assertEqual(response.status_code, 404)

    @patch("payments.daraja.requests.request")
    def test_callback_settles_the_payment(self, mock_request):
        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_view")
        payment = Payment.objects.create(
            customer=self.customer,
            package=self.package,
            amount=Decimal("10.00"),
            phone=self.customer.phone,
            status=Payment.Status.PENDING,
            checkout_request_id="ws_CO_view",
        )

        response = self.post_callback(self.secret, self.success_payload("ws_CO_view"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ResultCode": 0, "ResultDesc": "Accepted"})
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.SUCCESS)

    def test_callback_acknowledges_garbage_without_crashing(self):
        response = self.client.post(
            reverse("payments:mpesa-callback", args=[self.secret]),
            data="{{{not json",
            content_type="application/json",
        )
        # Always 200 so Safaricom does not retry-storm us.
        self.assertEqual(response.status_code, 200)

    def test_callback_from_a_disallowed_ip_is_404(self):
        with override_settings(MPESA_ALLOWED_CALLBACK_IPS=["203.0.113.9"]):
            response = self.post_callback(self.secret, {})
        self.assertEqual(response.status_code, 404)


class ReconcileCommandTests(TestCase):
    @override_settings(**MPESA_TEST_SETTINGS)
    @patch("payments.daraja.requests.request")
    def test_command_runs_and_reports(self, mock_request):
        from io import StringIO

        from django.core.management import call_command

        mock_request.side_effect = make_requests_mock(checkout_request_id="ws_CO_cmd")
        package = Package.objects.create(
            name="1 Hour",
            price=Decimal("10.00"),
            duration_minutes=60,
            speed_down_kbps=2048,
            speed_up_kbps=1024,
        )
        customer = Customer.objects.create(phone="254712345678")
        payment = Payment.objects.create(
            customer=customer,
            package=package,
            amount=Decimal("10.00"),
            phone=customer.phone,
            status=Payment.Status.PENDING,
            # Reconciliation only queries payments that have a checkout ID.
            checkout_request_id="ws_CO_cmd",
        )
        Payment.objects.filter(pk=payment.pk).update(
            created_at=timezone.now() - timedelta(minutes=5)
        )

        out = StringIO()
        call_command("reconcile_pending_payments", stdout=out)

        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.SUCCESS)
        self.assertIn("Finalized 1 payment", out.getvalue())

    @override_settings(
        MPESA_CONSUMER_KEY="", MPESA_CONSUMER_SECRET="", MPESA_SHORTCODE="", MPESA_PASSKEY=""
    )
    def test_command_is_safe_without_configuration(self):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("reconcile_pending_payments", stdout=out)
        self.assertIn("Finalized 0 payment", out.getvalue())