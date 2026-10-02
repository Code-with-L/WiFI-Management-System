from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from customers.models import Customer
from packages.models import Package
from payments.models import Payment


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
        self.assertFalse(payment.is_successful)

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