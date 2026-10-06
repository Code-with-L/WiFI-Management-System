"""Tests for the customer portal.

M-Pesa is mocked at the service boundary so the whole purchase flow is testable
offline. Nothing here contacts Safaricom.
"""

import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from customers.models import Customer
from packages.models import Package
from payments.models import Payment
from sessions_log.models import SessionLog
from vouchers.models import Voucher

from . import services

PHONE = "0712345678"
NORMALIZED = "254712345678"


def make_package(**overrides):
    defaults = {
        "name": "1 Hour",
        "price": Decimal("10.00"),
        "duration_minutes": 60,
        "speed_down_kbps": 2000,
        "speed_up_kbps": 1000,
        "max_devices": 1,
    }
    defaults.update(overrides)
    return Package.objects.create(**defaults)


def paid_payment(*, customer, package, receipt="QJG7RT61SV", checkout=None):
    """A settled payment with its voucher already issued."""
    now = timezone.now()
    voucher = Voucher.objects.create(
        package=package,
        customer=customer,
        status=Voucher.Status.ACTIVE,
        activated_at=now,
        expires_at=now + timedelta(minutes=package.duration_minutes),
    )
    if checkout is None:
        # The column is unique, so derive it from the receipt.
        checkout = "ws_CO_" + receipt[:10]
    return Payment.objects.create(
        customer=customer,
        package=package,
        amount=package.price,
        phone=customer.phone,
        status=Payment.Status.SUCCESS,
        mpesa_receipt=receipt,
        checkout_request_id=checkout,
        voucher=voucher,
    )


def pending_payment(*, customer, package, token, minutes_old=0):
    payment = Payment.objects.create(
        customer=customer,
        package=package,
        amount=package.price,
        phone=customer.phone,
        status=Payment.Status.PENDING,
        checkout_request_id="ws_CO_" + token[:6],
    )
    if minutes_old:
        Payment.objects.filter(pk=payment.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes_old)
        )
        payment.refresh_from_db()
    return payment


# ---------------------------------------------------------------------------
# Package list
# ---------------------------------------------------------------------------
class PackagesPageTests(TestCase):
    def setUp(self):
        self.active = make_package(name="1 Hour")
        self.other = make_package(name="1 Day", price=Decimal("50.00"), duration_minutes=1440)
        self.hidden = make_package(name="Retired", is_active=False)

    def test_home_lists_only_active_packages(self):
        response = self.client.get(reverse("portal:packages"))
        self.assertEqual(response.status_code, 200)
        packages = list(response.context["packages"])
        self.assertEqual(packages, [self.active, self.other])
        self.assertNotIn(self.hidden, packages)

    def test_card_shows_price_duration_and_specs(self):
        response = self.client.get(reverse("portal:packages"))
        html = response.content.decode()
        self.assertIn("KES 10", html)
        self.assertIn("1 hour", html)  # duration_display
        self.assertIn("2000 / 1000 kbps", html)
        self.assertIn("Unlimited", html)
        self.assertIn(reverse("portal:buy", args=[self.active.pk]), html)

    def test_swahili_switch_changes_the_copy(self):
        response = self.client.get(reverse("portal:packages"), {"lang": "sw"})
        html = response.content.decode()
        self.assertIn("Chagua kifurushi", html)
        self.assertNotIn("Choose a package", html)


# ---------------------------------------------------------------------------
# Purchase flow
# ---------------------------------------------------------------------------
class PurchaseFlowTests(TestCase):
    def setUp(self):
        cache.clear()
        self.package = make_package()
        self.customer = Customer.objects.create(phone=NORMALIZED)

    def test_buy_page_shows_package_and_csrf_token(self):
        response = self.client.get(reverse("portal:buy", args=[self.package.pk]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("KES 10", html)
        self.assertIn("csrfmiddlewaretoken", html)
        self.assertIn("data-guard", html)  # double-tap guard

    def test_inactive_package_is_not_buyable(self):
        self.package.is_active = False
        self.package.save()
        response = self.client.get(reverse("portal:buy", args=[self.package.pk]))
        self.assertEqual(response.status_code, 404)

    @patch("portal.views.initiate_payment")
    def test_purchase_calls_the_existing_service_and_redirects(self, mock_initiate):
        payment = pending_payment(customer=self.customer, package=self.package, token="abcdef")
        mock_initiate.return_value = payment

        response = self.client.post(
            reverse("portal:start-payment", args=[self.package.pk]),
            {"phone": PHONE},
        )

        self.assertRedirects(response, reverse("portal:pay"))
        # The existing service is used, not reimplemented.
        mock_initiate.assert_called_once_with(phone=NORMALIZED, package_id=self.package.pk)
        # The token is kept server-side only.
        self.assertEqual(self.client.session["portal_payment_token"], payment.public_token)

    @patch("portal.views.initiate_payment")
    def test_payment_token_never_appears_in_a_url(self, mock_initiate):
        payment = pending_payment(customer=self.customer, package=self.package, token="abcdef")
        mock_initiate.return_value = payment

        response = self.client.post(
            reverse("portal:start-payment", args=[self.package.pk]), {"phone": PHONE}
        )
        self.assertNotIn(payment.public_token, response["Location"])
        self.assertNotIn(str(payment.pk), response["Location"])

    @patch("portal.views.initiate_payment")
    def test_bad_phone_is_rejected_before_calling_mpesa(self, mock_initiate):
        response = self.client.post(
            reverse("portal:start-payment", args=[self.package.pk]), {"phone": "12345"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("valid phone number", response.content.decode())
        mock_initiate.assert_not_called()

    @patch("portal.views.initiate_payment")
    def test_non_mobile_prefix_is_rejected_with_a_hint(self, mock_initiate):
        # 022 is not a Kenyan mobile prefix; core.validators rejects it.
        response = self.client.post(
            reverse("portal:start-payment", args=[self.package.pk]), {"phone": "0221234567"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("0712345678", response.content.decode())
        mock_initiate.assert_not_called()

    @patch("portal.views.initiate_payment")
    def test_validation_error_is_shown_to_the_customer(self, mock_initiate):
        from payments.services import PaymentValidationError

        mock_initiate.side_effect = PaymentValidationError("Package not found")
        response = self.client.post(
            reverse("portal:start-payment", args=[self.package.pk]), {"phone": PHONE}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Package not found", response.content.decode())

    @patch("portal.views.initiate_payment")
    def test_duplicate_pending_payment_is_reported(self, mock_initiate):
        from payments.services import DuplicatePendingPaymentError

        mock_initiate.side_effect = DuplicatePendingPaymentError("Already in progress")
        response = self.client.post(
            reverse("portal:start-payment", args=[self.package.pk]), {"phone": PHONE}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Already in progress", response.content.decode())

    def test_waiting_page_needs_a_payment_in_session(self):
        response = self.client.get(reverse("portal:pay"))
        self.assertRedirects(response, reverse("portal:packages"))

    def test_waiting_page_polls_with_htmx_and_vendored_script(self):
        payment = pending_payment(customer=self.customer, package=self.package, token="abcdef")
        session = self.client.session
        session["portal_payment_token"] = payment.public_token
        session.save()

        response = self.client.get(reverse("portal:pay"))
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn("every 3s", html)
        self.assertIn("/static/portal/htmx.min.js", html)
        # No CDN, no external origin.
        self.assertNotIn("cdn.", html)
        self.assertNotIn("https://", html)


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------
class PollingFragmentTests(TestCase):
    def setUp(self):
        cache.clear()
        self.package = make_package()
        self.customer = Customer.objects.create(phone=NORMALIZED)

    def poll(self, payment):
        session = self.client.session
        session["portal_payment_token"] = payment.public_token
        session.save()
        return self.client.get(reverse("portal:pay-status"))

    def test_pending_keeps_polling(self):
        payment = pending_payment(customer=self.customer, package=self.package, token="abcdef")
        html = self.poll(payment).content.decode()
        self.assertIn("every 3s", html)
        self.assertIn("Waiting for confirmation", html)

    def test_success_shows_the_code_and_stops_polling(self):
        payment = paid_payment(customer=self.customer, package=self.package)
        html = self.poll(payment).content.decode()
        self.assertIn(payment.voucher.code, html)
        self.assertNotIn("every 3s", html)  # terminal fragment
        self.assertIn("data-copy", html)

    def test_failure_stops_polling_without_leaking_internals(self):
        payment = Payment.objects.create(
            customer=self.customer,
            package=self.package,
            amount=self.package.price,
            phone=self.customer.phone,
            status=Payment.Status.FAILED,
            failure_reason="Daraja rejected STK push: HTTP 500 Internal Server Error",
        )
        html = self.poll(payment).content.decode()
        self.assertNotIn("every 3s", html)
        self.assertIn("Payment not completed", html)
        # The raw Safaricom-side message is not customer-facing copy.
        self.assertNotIn("HTTP 500", html)
        self.assertNotIn("Daraja", html)

    def test_cancellation_has_its_own_message(self):
        payment = Payment.objects.create(
            customer=self.customer,
            package=self.package,
            amount=self.package.price,
            phone=self.customer.phone,
            status=Payment.Status.CANCELLED,
        )
        html = self.poll(payment).content.decode()
        self.assertIn("Payment cancelled", html)

    def test_timeout_offers_retry_and_already_paid(self):
        payment = pending_payment(
            customer=self.customer, package=self.package, token="abcdef", minutes_old=5
        )
        html = self.poll(payment).content.decode()
        self.assertNotIn("every 3s", html)
        self.assertIn("Still waiting?", html)
        self.assertIn(reverse("portal:recover"), html)

    def test_no_payment_in_session_is_404(self):
        response = self.client.get(reverse("portal:pay-status"))
        self.assertEqual(response.status_code, 404)

    def test_another_customers_token_cannot_be_polled(self):
        """The token is looked up from the session, so a guess gets nothing."""
        stranger = Customer.objects.create(phone="0722000000")
        stranger_payment = paid_payment(customer=stranger, package=self.package)
        session = self.client.session
        session["portal_payment_token"] = "not-a-real-token"
        session.save()

        response = self.client.get(reverse("portal:pay-status"))
        self.assertEqual(response.status_code, 404)
        self.assertNotIn(stranger_payment.voucher.code, response.content.decode())


# ---------------------------------------------------------------------------
# Sign in
# ---------------------------------------------------------------------------
class LoginTests(TestCase):
    def setUp(self):
        cache.clear()
        self.package = make_package(max_devices=3)
        self.customer = Customer.objects.create(phone=NORMALIZED)
        self.payment = paid_payment(customer=self.customer, package=self.package)
        self.code = self.payment.voucher.code

    def sign_in(self, phone=PHONE, code=None):
        return self.client.post(
            reverse("portal:login"),
            {"phone": phone, "code": code or self.code},
        )

    def test_successful_sign_in(self):
        response = self.sign_in()
        self.assertRedirects(response, reverse("portal:account"))
        self.assertEqual(self.client.session["portal_customer_id"], self.customer.pk)

    def test_code_is_matched_case_insensitively(self):
        response = self.client.post(
            reverse("portal:login"), {"phone": PHONE, "code": self.code.lower()}
        )
        self.assertRedirects(response, reverse("portal:account"))

    def test_wrong_code_and_unknown_phone_give_the_same_message(self):
        wrong_code = self.client.post(
            reverse("portal:login"), {"phone": PHONE, "code": "ZZZZ9999"}
        ).content.decode()
        unknown_phone = self.client.post(
            reverse("portal:login"), {"phone": "0729999999", "code": self.code}
        ).content.decode()

        for html in (wrong_code, unknown_phone):
            self.assertIn("Phone number or voucher code not recognised", html)
        # Neither leaks whether the number exists.
        self.assertNotIn("does not exist", unknown_phone)

    def test_lockout_after_max_attempts(self):
        for _ in range(settings.LOGIN_MAX_ATTEMPTS):
            self.sign_in(code="WRONG1")

        response = self.sign_in(code="WRONG1")
        self.assertEqual(response.status_code, 429)
        self.assertIn("Too many attempts", response.content.decode())
        self.assertIn(str(settings.LOGIN_LOCKOUT_SECONDS // 60), response.content.decode())
        # Never signed in along the way.
        self.assertIsNone(self.client.session.get("portal_customer_id"))

    def test_correct_credentials_after_a_lockout_are_still_refused(self):
        for _ in range(settings.LOGIN_MAX_ATTEMPTS):
            self.sign_in(code="WRONG1")
        response = self.sign_in()  # right code, still locked
        self.assertEqual(response.status_code, 429)

    def test_lockout_is_per_phone_too(self):
        """One customer's failures lock that customer out.

        Behaviour change, deliberately. This used to assert the opposite for the
        shared address -- that a different phone on the same IP is refused once
        the customer's own counter filled -- because a single number of attempts
        was shared between the two scopes. On a hotspot, where every customer
        arrives through the site's one public address, that meant five wrong codes
        from one customer locked out everyone, and anyone who knew the shop
        existed could cause it deliberately.
        """
        for _ in range(settings.LOGIN_MAX_ATTEMPTS):
            self.sign_in(code="WRONG1")
        # The same phone is still refused, right code or not.
        self.assertEqual(self.sign_in().status_code, 429)

    def test_a_few_failures_do_not_lock_out_a_different_customer(self):
        """The point of the change: the shared address is not a shared lockout.

        One customer mashing the wrong code is their own problem.
        """
        for _ in range(settings.LOGIN_MAX_ATTEMPTS + 2):
            self.sign_in(code="WRONG1")
        response = self.client.post(
            reverse("portal:login"), {"phone": "0728888888", "code": "WRONG1"}
        )
        self.assertNotEqual(
            response.status_code, 429,
            "another customer behind the same public address must not be locked "
            "out by someone else's mistakes",
        )

    def test_a_runaway_from_one_address_is_still_locked_out(self):
        """The per-IP backstop survives, just at a shop-sized threshold.

        Without this, "make per-IP generous" would mean "delete the per-IP limit",
        and an attacker with one machine could grind through the login form
        indefinitely.

        The attempts use *different* numbers, which is both the realistic attack
        and the only way to drive this counter: the per-phone lockout fires after
        five and the view then short-circuits, so hammering one number would
        never reach the per-IP threshold at all.
        """
        from django.urls import reverse as _reverse

        for n in range(settings.LOGIN_MAX_ATTEMPTS_PER_IP + 1):
            self.client.post(
                _reverse("portal:login"),
                {"phone": f"0712{n:06d}", "code": "WRONG1"},
            )
        response = self.client.post(
            _reverse("portal:login"), {"phone": "0728888888", "code": "WRONG1"}
        )
        self.assertEqual(
            response.status_code, 429,
            "a runaway from one address must still be stopped, and the threshold "
            "must be the per-IP one, not the per-phone one",
        )

    def test_blocked_customer_cannot_sign_in(self):
        self.customer.is_blocked = True
        self.customer.save()
        response = self.sign_in()
        self.assertEqual(response.status_code, 200)
        self.assertIn("Phone number or voucher code not recognised", response.content.decode())
        self.assertIsNone(self.client.session.get("portal_customer_id"))

    def test_sign_out_clears_the_session(self):
        self.sign_in()
        self.client.post(reverse("portal:logout"))
        self.assertNotIn("portal_customer_id", self.client.session)

    def test_account_requires_sign_in(self):
        response = self.client.get(reverse("portal:account"))
        self.assertRedirects(response, reverse("portal:login"))


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------
class AccountTests(TestCase):
    def setUp(self):
        cache.clear()
        self.package = make_package(duration_minutes=120, max_devices=3, data_limit_mb=2048)
        self.customer = Customer.objects.create(phone=NORMALIZED)
        self.payment = paid_payment(customer=self.customer, package=self.package)

    def sign_in(self):
        self.client.post(
            reverse("portal:login"),
            {"phone": PHONE, "code": self.payment.voucher.code},
        )

    def test_shows_remaining_time_data_and_devices(self):
        self.sign_in()
        SessionLog.objects.create(
            customer=self.customer,
            voucher=self.payment.voucher,
            mac_address="AA:BB:CC:00:11:22",
            data_used_mb=Decimal("512.50"),
        )
        SessionLog.objects.create(
            customer=self.customer,
            voucher=self.payment.voucher,
            mac_address="AA:BB:CC:00:11:33",
            data_used_mb=Decimal("100.00"),
        )

        response = self.client.get(reverse("portal:account"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # 512.5 + 100 summed across the customer's sessions.
        self.assertIn("612.5", html)
        self.assertIn("2048", html)  # data limit
        self.assertIn("2 of 3 devices", html)  # 2 open sessions of 3 allowed
        # Remaining time is humanised, and the singular is used correctly.
        self.assertIn("1 hour 59 minutes", html)

    def test_unlimited_package_shows_unlimited(self):
        package = make_package(name="Unlimited", data_limit_mb=None)
        customer = Customer.objects.create(phone="0722000000")
        payment = paid_payment(customer=customer, package=package, receipt="RCP2")
        self.client.post(
            reverse("portal:login"), {"phone": "0722000000", "code": payment.voucher.code}
        )
        html = self.client.get(reverse("portal:account")).content.decode()
        self.assertIn("Unlimited", html)

    def test_expired_voucher_reports_expired(self):
        voucher = self.payment.voucher
        voucher.expires_at = timezone.now() - timedelta(minutes=1)
        voucher.save()
        self.sign_in()

        html = self.client.get(reverse("portal:account")).content.decode()
        self.assertIn("Expired", html)

    def test_usage_before_activation_is_not_counted(self):
        old_session = SessionLog.objects.create(
            customer=self.customer,
            mac_address="AA:BB:CC:00:11:44",
            data_used_mb=Decimal("9999.00"),
            started_at=timezone.now() - timedelta(days=3),
        )
        self.sign_in()
        html = self.client.get(reverse("portal:account")).content.decode()
        self.assertNotIn("9999", html)
        self.assertTrue(old_session.pk)


# ---------------------------------------------------------------------------
# Payment history / cross-customer isolation
# ---------------------------------------------------------------------------
class PaymentHistoryIsolationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.package = make_package()
        self.alice = Customer.objects.create(phone="0711111111")
        self.bob = Customer.objects.create(phone="0722222222")

        self.alice_payment = paid_payment(
            customer=self.alice, package=self.package, receipt="ALICE001", checkout="ws_CO_alice"
        )
        self.bob_payment = paid_payment(
            customer=self.bob, package=self.package, receipt="BOB00001", checkout="ws_CO_bob"
        )

    def test_history_shows_only_the_signed_in_customers_payments(self):
        self.client.post(
            reverse("portal:login"),
            {"phone": "0711111111", "code": self.alice_payment.voucher.code},
        )

        response = self.client.get(reverse("portal:payment-history"))
        self.assertEqual(response.status_code, 200)
        payments = list(response.context["payments"])
        self.assertEqual(payments, [self.alice_payment])

        html = response.content.decode()
        self.assertIn("ALICE001", html)
        # Bob's receipt must not appear anywhere on the page.
        self.assertNotIn("BOB00001", html)

    def test_history_requires_sign_in(self):
        response = self.client.get(reverse("portal:payment-history"))
        self.assertRedirects(response, reverse("portal:login"))

    def test_customer_b_sees_only_their_own(self):
        self.client.post(
            reverse("portal:login"),
            {"phone": "0722222222", "code": self.bob_payment.voucher.code},
        )
        html = self.client.get(reverse("portal:payment-history")).content.decode()
        self.assertIn("BOB00001", html)
        self.assertNotIn("ALICE001", html)

    def test_history_is_paginated_newest_first(self):
        package = self.package
        for index in range(12):
            Payment.objects.create(
                customer=self.alice,
                package=package,
                amount=package.price,
                phone=self.alice.phone,
                status=Payment.Status.SUCCESS,
                mpesa_receipt=f"AL{index:05d}",
            )
        self.client.post(
            reverse("portal:login"),
            {"phone": "0711111111", "code": self.alice_payment.voucher.code},
        )
        response = self.client.get(reverse("portal:payment-history"))
        page = response.context["page"]
        self.assertEqual(len(page.object_list), 10)
        self.assertTrue(page.has_next())
        # Newest first.
        self.assertEqual(page.object_list[0].created_at, max(p.created_at for p in page.object_list))

        second = self.client.get(reverse("portal:payment-history"), {"page": 2})
        # 1 seeded payment + 12 created = 13, so 10 on page one and 3 here.
        self.assertEqual(len(second.context["page"].object_list), 3)


# ---------------------------------------------------------------------------
# Redeem
# ---------------------------------------------------------------------------
class RedeemTests(TestCase):
    def setUp(self):
        cache.clear()
        self.package = make_package(duration_minutes=90)
        self.customer = Customer.objects.create(phone=NORMALIZED)

    def unused_voucher(self, **overrides):
        defaults = {"package": self.package, "status": Voucher.Status.UNUSED}
        defaults.update(overrides)
        return Voucher.objects.create(**defaults)

    def test_redeem_activates_and_links_the_customer(self):
        voucher = self.unused_voucher()
        response = self.client.post(
            reverse("portal:redeem"), {"phone": PHONE, "code": voucher.code}
        )
        self.assertEqual(response.status_code, 200)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, Voucher.Status.ACTIVE)
        self.assertEqual(voucher.customer, self.customer)
        self.assertIsNotNone(voucher.activated_at)
        self.assertIsNotNone(voucher.expires_at)
        # Signed in so the account page works straight after.
        self.assertEqual(self.client.session["portal_customer_id"], self.customer.pk)

    def test_expiry_follows_the_package_duration(self):
        voucher = self.unused_voucher()
        self.client.post(reverse("portal:redeem"), {"phone": PHONE, "code": voucher.code})
        voucher.refresh_from_db()
        minutes = (voucher.expires_at - voucher.activated_at).total_seconds() / 60
        self.assertAlmostEqual(minutes, 90, delta=1)

    def test_code_is_matched_case_insensitively(self):
        voucher = self.unused_voucher()
        response = self.client.post(
            reverse("portal:redeem"), {"phone": PHONE, "code": voucher.code.lower()}
        )
        self.assertEqual(response.status_code, 200)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, Voucher.Status.ACTIVE)

    def test_only_one_redemption_can_succeed(self):
        """A code can only be activated once, and the row is locked while checked.

        The lock is what makes this safe under real concurrency: two simultaneous
        redemptions serialize on the row, so the loser re-reads the activated
        voucher and is rejected. That is asserted directly below by checking the
        emitted SQL takes FOR UPDATE, which is deterministic; a threaded test
        would only prove the database can deadlock, not that our code is right.
        """
        voucher = self.unused_voucher()

        first = services.redeem_voucher(code=voucher.code, customer=self.customer)
        self.assertEqual(first.status, Voucher.Status.ACTIVE)

        with self.assertRaises(services.RedemptionError) as ctx:
            services.redeem_voucher(code=voucher.code, customer=self.customer)
        self.assertEqual(ctx.exception.reason, "used")

        voucher.refresh_from_db()
        self.assertEqual(voucher.customer, self.customer)  # not stolen by the loser

    def test_redeem_takes_a_row_lock(self):
        voucher = self.unused_voucher()
        with CaptureQueriesContext(connection) as queries:
            services.redeem_voucher(code=voucher.code, customer=self.customer)
        self.assertTrue(
            any("FOR UPDATE" in query["sql"].upper() for query in queries.captured_queries),
            "redeem_voucher must lock the voucher row with select_for_update",
        )

    def test_unknown_code_is_rejected(self):
        with self.assertRaises(services.RedemptionError) as ctx:
            services.redeem_voucher(code="NOPE1234", customer=self.customer)
        self.assertEqual(ctx.exception.reason, "invalid")

    def test_revoked_code_is_rejected(self):
        voucher = self.unused_voucher(status=Voucher.Status.REVOKED)
        with self.assertRaises(services.RedemptionError) as ctx:
            services.redeem_voucher(code=voucher.code, customer=self.customer)
        self.assertEqual(ctx.exception.reason, "revoked")

    def test_past_expiry_is_rejected_even_while_unused(self):
        voucher = self.unused_voucher(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        with self.assertRaises(services.RedemptionError) as ctx:
            services.redeem_voucher(code=voucher.code, customer=self.customer)
        self.assertEqual(ctx.exception.reason, "expired")

    def test_already_active_code_is_rejected(self):
        voucher = self.unused_voucher()
        services.redeem_voucher(code=voucher.code, customer=self.customer)
        with self.assertRaises(services.RedemptionError) as ctx:
            services.redeem_voucher(code=voucher.code, customer=self.customer)
        self.assertEqual(ctx.exception.reason, "used")

    def test_redeem_creates_the_customer_if_new(self):
        voucher = self.unused_voucher()
        self.client.post(
            reverse("portal:redeem"), {"phone": "0733000000", "code": voucher.code}
        )
        voucher.refresh_from_db()
        self.assertEqual(voucher.customer.phone, "254733000000")

    def test_blocked_customer_cannot_redeem(self):
        voucher = self.unused_voucher()
        Customer.objects.filter(pk=self.customer.pk).update(is_blocked=True)
        response = self.client.post(
            reverse("portal:redeem"), {"phone": PHONE, "code": voucher.code}
        )
        self.assertEqual(response.status_code, 403)
        voucher.refresh_from_db()
        self.assertEqual(voucher.status, Voucher.Status.UNUSED)

    def test_error_messages_are_distinct_but_plain(self):
        voucher = self.unused_voucher(status=Voucher.Status.REVOKED)
        response = self.client.post(
            reverse("portal:redeem"), {"phone": PHONE, "code": voucher.code}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("not valid", response.content.decode())


# ---------------------------------------------------------------------------
# Blocked customers
# ---------------------------------------------------------------------------
class BlockedCustomerTests(TestCase):
    def setUp(self):
        cache.clear()
        self.package = make_package()
        self.blocked = Customer.objects.create(phone=NORMALIZED, is_blocked=True)

    def test_cannot_buy(self):
        response = self.client.post(
            reverse("portal:start-payment", args=[self.package.pk]),
            {"phone": PHONE},
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("cannot be used right now", response.content.decode())
        # Nothing was started.
        self.assertNotIn("portal_payment_token", self.client.session)

    def test_blocked_page_does_not_say_why(self):
        voucher = Voucher.objects.create(package=self.package)
        blocked = self.client.post(
            reverse("portal:redeem"), {"phone": PHONE, "code": voucher.code}
        )
        self.assertEqual(blocked.status_code, 403)
        body = blocked.content.decode()
        self.assertIn("contact the operator", body)
        # No reason, no staff notes, no internal wording.
        self.assertNotIn("is_blocked", body)
        self.assertNotIn("fraud", body.lower())

    def test_signing_in_after_a_block_drops_the_session(self):
        """A customer blocked mid-session loses access on the next request."""
        customer = Customer.objects.create(phone="0722000000")
        payment = paid_payment(customer=customer, package=self.package, receipt="RCPT01")
        self.client.post(
            reverse("portal:login"), {"phone": "0722000000", "code": payment.voucher.code}
        )
        self.assertIn("portal_customer_id", self.client.session)

        Customer.objects.filter(pk=customer.pk).update(is_blocked=True)
        response = self.client.get(reverse("portal:account"))
        self.assertRedirects(response, reverse("portal:login"))
        self.assertNotIn("portal_customer_id", self.client.session)


# ---------------------------------------------------------------------------
# Recover a lost code
# ---------------------------------------------------------------------------
class RecoverVoucherTests(TestCase):
    def setUp(self):
        cache.clear()
        self.package = make_package()
        self.customer = Customer.objects.create(phone=NORMALIZED)
        self.payment = paid_payment(customer=self.customer, package=self.package)

    def step_one(self, phone=PHONE):
        return self.client.post(reverse("portal:recover"), {"phone": phone})

    def test_step_one_reveals_nothing_about_the_code(self):
        # Step 1 must not disclose any part of the code. It used to render the
        # last four characters for a known number and a different template
        # branch for an unknown one, which was an unauthenticated enumeration
        # oracle that also handed over a third of the bearer token.
        response = self.step_one()
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        masked = services.mask_voucher_code(self.payment.voucher.code)
        self.assertEqual(masked, "****" + self.payment.voucher.code[-4:])
        self.assertNotIn(masked, html)
        self.assertNotIn(self.payment.voucher.code, html)
        # No part of it at all.
        self.assertNotIn(self.payment.voucher.code[-4:], html)

    def test_step_one_is_identical_for_an_unknown_number(self):
        html = self.step_one(phone="0799999999").content.decode()
        self.assertNotIn("****", html)
        # No hint that this number has never paid.
        self.assertNotIn("no code", html.lower())

    def test_step_one_hit_and_miss_render_the_same_shape(self):
        """The two responses must be indistinguishable, not merely both 200."""
        hit = self.step_one().content.decode()
        self.client.cookies.clear()
        miss = self.step_one(phone="0799999999").content.decode()

        def normalise(html):
            # The CSRF token is per-response by design; everything else that
            # differs would be the leak.
            html = re.sub(r'name="csrfmiddlewaretoken" value="[^"]+"', "CSRF", html)
            return re.sub(r"\s+", " ", html).strip()

        self.assertEqual(normalise(hit), normalise(miss))

    def test_reveal_requires_the_right_receipt(self):
        self.step_one()
        response = self.client.post(
            reverse("portal:reveal-code"), {"receipt": "WRONG123"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(self.payment.voucher.code, response.content.decode())

    def test_reveal_with_the_right_receipt_shows_the_code(self):
        self.step_one()
        response = self.client.post(
            reverse("portal:reveal-code"), {"receipt": self.payment.mpesa_receipt}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.payment.voucher.code, response.content.decode())

    def test_receipt_is_case_insensitive(self):
        self.step_one()
        response = self.client.post(
            reverse("portal:reveal-code"), {"receipt": self.payment.mpesa_receipt.lower()}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.payment.voucher.code, response.content.decode())

    def test_receipt_from_another_number_is_refused(self):
        other = Customer.objects.create(phone="0722000000")
        other_payment = paid_payment(
            customer=other, package=self.package, receipt="OTHER01", checkout="ws_CO_other"
        )
        self.step_one(phone=PHONE)
        response = self.client.post(
            reverse("portal:reveal-code"), {"receipt": other_payment.mpesa_receipt}
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(self.payment.voucher.code, response.content.decode())

    def test_reveal_without_a_prior_lookup_redirects(self):
        response = self.client.post(reverse("portal:reveal-code"), {"receipt": "ANY12345"})
        self.assertRedirects(response, reverse("portal:recover"))

    def test_successful_reveal_clears_the_lookup_hint(self):
        self.step_one()
        self.client.post(
            reverse("portal:reveal-code"), {"receipt": self.payment.mpesa_receipt}
        )
        # Cannot replay the reveal with a different receipt afterwards.
        response = self.client.post(reverse("portal:reveal-code"), {"receipt": "OTHER01"})
        self.assertRedirects(response, reverse("portal:recover"))

    def test_reveal_is_rate_limited(self):
        self.step_one()
        for _ in range(settings.LOGIN_MAX_ATTEMPTS):
            self.client.post(reverse("portal:reveal-code"), {"receipt": "WRONG123"})
        response = self.client.post(reverse("portal:reveal-code"), {"receipt": "WRONG123"})
        self.assertEqual(response.status_code, 429)
        self.assertIn("Too many attempts", response.content.decode())

    def test_pending_payment_is_not_recoverable(self):
        """Only settled payments with a voucher can be recovered."""
        customer = Customer.objects.create(phone="0733000000")
        pending_payment(customer=customer, package=self.package, token="zzzzzz")
        html = self.step_one(phone="0733000000").content.decode()
        self.assertNotIn("****", html)


# ---------------------------------------------------------------------------
# Cross-cutting
# ---------------------------------------------------------------------------
class PortalSecurityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.package = make_package()

    def test_security_headers_are_present(self):
        response = self.client.get(reverse("portal:packages"))
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertIn("default-src 'self'", response["Content-Security-Policy"])

    def test_csp_forbids_inline_and_external_scripts(self):
        response = self.client.get(reverse("portal:packages"))
        csp = response["Content-Security-Policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)

    def test_every_post_form_carries_a_csrf_token(self):
        customer = Customer.objects.create(phone=NORMALIZED)
        voucher = Voucher.objects.create(package=self.package, customer=customer)
        urls = [
            reverse("portal:buy", args=[self.package.pk]),
            reverse("portal:start-payment", args=[self.package.pk]),
            reverse("portal:login"),
            reverse("portal:redeem"),
            reverse("portal:recover"),
        ]
        for url in urls:
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                self.assertIn("csrfmiddlewaretoken", html)
        self.assertEqual(voucher.status, Voucher.Status.UNUSED)

    def test_post_without_csrf_is_rejected(self):
        from django.test import Client

        csrf_client = Client(enforce_csrf_checks=True)
        response = csrf_client.post(reverse("portal:login"), {"phone": PHONE, "code": "ABC"})
        self.assertEqual(response.status_code, 403)

    def test_pages_load_no_external_assets(self):
        for url in [
            reverse("portal:packages"),
            reverse("portal:redeem"),
            reverse("portal:recover"),
            reverse("portal:login"),
        ]:
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                self.assertNotIn("//cdn", html)
                self.assertNotIn("http://", html)
                self.assertNotIn("https://", html)

    def test_htmx_is_served_from_local_static(self):
        response = self.client.get("/static/portal/htmx.min.js")
        self.assertEqual(response.status_code, 200)
        # WhiteNoise streams files, so read the chunks rather than .content.
        body = b"".join(response.streaming_content)
        self.assertIn(b"htmx", body[:200])

    def test_portal_pages_are_not_indexed(self):
        response = self.client.get(reverse("portal:packages"))
        self.assertIn("noindex", response.content.decode())

    def test_vendored_assets_are_collectable(self):
        from django.contrib.staticfiles import finders

        self.assertTrue(finders.find("portal/htmx.min.js"))
        self.assertTrue(finders.find("portal/portal.css"))
        self.assertTrue(finders.find("portal/portal.js"))


class TranslationTests(TestCase):
    def test_every_language_has_the_same_keys(self):
        from portal.translations import STRINGS

        english = set(STRINGS["en"])
        swahili = set(STRINGS["sw"])
        self.assertEqual(english - swahili, set(), "missing Swahili strings")
        self.assertEqual(swahili - english, set(), "extra Swahili strings")

    def test_unknown_key_falls_back_to_english_then_the_key(self):
        from portal.translations import translate

        self.assertEqual(translate("does_not_exist", "sw"), "does_not_exist")
        self.assertEqual(translate("nav_plans", "sw"), "Vifurushi")
        self.assertEqual(translate("nav_plans", "zz"), "Packages")

    def test_language_sticks_in_the_session(self):
        self.client.get(reverse("portal:packages"), {"lang": "sw"})
        html = self.client.get(reverse("portal:packages")).content.decode()
        self.assertIn("Chagua kifurushi", html)

    def test_masking_helper(self):
        self.assertEqual(services.mask_voucher_code("ABCD2345"), "****2345")
        self.assertEqual(services.mask_voucher_code("AB"), "**")

    def test_remaining_label_is_human(self):
        self.assertEqual(services.remaining_label(3600, "en"), "1 hour")
        self.assertEqual(services.remaining_label(9000, "en"), "2 hours 30 minutes")
        self.assertEqual(services.remaining_label(0, "en"), "0 minutes")
        self.assertEqual(services.remaining_label(None, "en"), "")
        self.assertIn("saa", services.remaining_label(3600, "sw"))