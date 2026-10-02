from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from core.validators import normalize_kenyan_phone, validate_kenyan_phone

from .models import Customer


class NormalizeKenyanPhoneTests(SimpleTestCase):
    """The validator must accept what customers type and store one format."""

    def test_accepts_every_common_input_format(self):
        cases = {
            # Local Kenyan format.
            "0712345678": "254712345678",
            # International, with and without punctuation.
            "+254712345678": "254712345678",
            "+254 712 345 678": "254712345678",
            "00254712345678": "254712345678",
            "254712345678": "254712345678",
            # National number without the trunk 0.
            "712345678": "254712345678",
            # Airtel (2541) numbers are valid Kenyan mobile numbers too.
            "0112345678": "254112345678",
            "+254112345678": "254112345678",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_kenyan_phone(raw), expected)

    def test_is_idempotent(self):
        once = normalize_kenyan_phone("0712345678")
        self.assertEqual(normalize_kenyan_phone(once), once)

    def test_rejects_invalid_numbers(self):
        invalid = [
            "",
            None,
            "abc",
            "12345",  # too short
            "071234567890123",  # too long
            "254812345678",  # 8 is not a mobile prefix
            "+2547123456",  # one digit short
        ]
        for raw in invalid:
            with self.subTest(raw=raw):
                with self.assertRaises(ValidationError):
                    normalize_kenyan_phone(raw)

    def test_field_validator_only_rejects(self):
        # Django discards the return value of field validators, so this one
        # validates without rewriting. Normalization lives in Customer.clean().
        self.assertEqual(validate_kenyan_phone("0712 345 678"), "0712 345 678")
        with self.assertRaises(ValidationError):
            validate_kenyan_phone("12345")


class CustomerModelTests(TestCase):
    def test_save_normalizes_phone(self):
        customer = Customer.objects.create(phone="0712345678")
        customer.refresh_from_db()
        self.assertEqual(customer.phone, "254712345678")

    def test_full_clean_normalizes_phone(self):
        # clean() rewrites the value, so uniqueness checks and the saved row
        # both see the normalized form.
        customer = Customer(phone="+254 712 345 678")
        customer.full_clean()
        self.assertEqual(customer.phone, "254712345678")

    def test_full_clean_reports_invalid_phone_without_raising(self):
        customer = Customer(phone="12345")
        with self.assertRaises(ValidationError) as ctx:
            customer.full_clean()
        self.assertIn("phone", ctx.exception.error_dict)

    def test_phone_is_unique(self):
        Customer.objects.create(phone="0712345678")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Customer.objects.create(phone="254712345678")

    def test_str_is_the_phone_number(self):
        self.assertEqual(str(Customer(phone="254712345678")), "254712345678")

    def test_defaults(self):
        customer = Customer.objects.create(phone="0712345678")
        self.assertFalse(customer.is_blocked)
        self.assertEqual(customer.notes, "")
        self.assertIsNotNone(customer.created_at)
        self.assertIsNotNone(customer.updated_at)


class CustomerAdminTests(TestCase):
    def setUp(self):
        User.objects.create_superuser(username="boss", password="pw", email="boss@example.com")
        self.client.login(username="boss", password="pw")

    def test_changelist_and_add_form_render(self):
        self.assertEqual(
            self.client.get(reverse("admin:customers_customer_changelist")).status_code, 200
        )
        response = self.client.get(reverse("admin:customers_customer_add"))
        self.assertEqual(response.status_code, 200)

    def test_admin_form_saves_the_normalized_phone(self):
        response = self.client.post(
            reverse("admin:customers_customer_add"),
            {"phone": "0712 345 678", "notes": "walk-in"},
        )
        self.assertEqual(response.status_code, 302)
        customer = Customer.objects.get()
        self.assertEqual(customer.phone, "254712345678")
        self.assertEqual(customer.notes, "walk-in")

    def test_admin_form_rejects_a_bad_phone(self):
        response = self.client.post(
            reverse("admin:customers_customer_add"),
            {"phone": "12345", "notes": ""},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "is not a valid Kenyan")
        self.assertEqual(Customer.objects.count(), 0)

    def test_block_and_unblock_actions(self):
        customers = [Customer.objects.create(phone=f"07123456{i:02d}") for i in range(3)]
        url = reverse("admin:customers_customer_changelist")
        selected = [customer.pk for customer in customers]

        self.client.post(
            url, {"action": "block_customers", "_selected_action": selected}, follow=True
        )
        self.assertEqual(Customer.objects.filter(is_blocked=True).count(), 3)

        self.client.post(
            url, {"action": "unblock_customers", "_selected_action": selected}, follow=True
        )
        self.assertEqual(Customer.objects.filter(is_blocked=False).count(), 3)

    def test_lifetime_value_column_sums_successful_payments(self):
        from decimal import Decimal

        from packages.models import Package
        from payments.models import Payment

        customer = Customer.objects.create(phone="0712345678")
        package = Package.objects.create(
            name="Hour",
            price=Decimal("20.00"),
            duration_minutes=60,
            speed_down_kbps=2000,
            speed_up_kbps=1000,
        )
        for amount, status in [
            ("20.00", Payment.Status.SUCCESS),
            ("30.00", Payment.Status.SUCCESS),
            ("99.00", Payment.Status.FAILED),
        ]:
            Payment.objects.create(
                customer=customer,
                package=package,
                amount=Decimal(amount),
                phone=customer.phone,
                status=status,
            )

        response = self.client.get(reverse("admin:customers_customer_changelist"))
        # 20 + 30 counted, the failed 99 ignored.
        self.assertContains(response, "50.00")